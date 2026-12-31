"""What actually happened on the wire to a model call.

A provider's health is judged from the HTTP status or the transport error of the request, never from the
exception a LangChain wrapper raises: wrappers name the same failure differently (Mistral's
``HTTPStatusError``, Gemini's ``GoogleAPIError``) and some a caller cannot tell from a bad request.

The gateway opens a ``WireOutcome`` for each call (a contextvar). One hook pair is installed on every
httpx client a model holds: the **request** event marks "sent" and caps the connect timeout, the
**response** event records the status. Bedrock goes through botocore events. Hooks only read the
contextvars and never raise, with one exception: a stage job's ``SendMeter`` refuses a request before it
leaves once the job has no failed sends left (``SendAllowanceSpent``), so an SDK's own retries cannot take a
job past its send cap.

Judging a finished call (``WireOutcome.judge``):

* a 2xx is a success, and any other 2xx-with-error the request's fault;
* 429, 5xx (529 included), a connect error, a reset, a hang at the ceiling (sent, no response) are failures;
* another 4xx is the request's fault: the provider answered;
* a caller's own budget running out is neutral.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx

from app.services.llm_gateway.rate_hints import RateHints, parse_rate_hints
from app.services.model_identity.transport.client_paths import iter_http_clients
from app.services.spend_guard.retry_policy import clamp_retry_after

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_CAP_S = 10.0
WIRE_MARKER = "_pipeshub_wire_hook"

OK, OK_UNRATED, FAIL, NEUTRAL, UNSENT = "ok", "ok_unrated", "fail", "neutral", "unsent"
_TOO_MANY_REQUESTS = 429
_SERVER_ERROR = 500


#: A request's address and the credential it carries. In memory only: never logged, and stored only as a stretched digest.
Origin = tuple[str, str]


@dataclass
class WireOutcome:
    sent: bool = False
    status: int | None = None
    requests: int = 0
    responses: int = 0
    error: str | None = None
    statuses: list[int] = field(default_factory=list)
    # A request of this call was refused before it left: its job had no failed sends left (``SendMeter``).
    allowance_refused: bool = False
    # The provider's Retry-After (seconds) on the last 429 or 503 it answered, when it sent one.
    retry_after: float | None = None
    # The rate limits the provider last stated in its headers, when it states them.
    rate_hints: RateHints | None = None
    # Where the request went and with which credential, to match it with the requests of people (``chat_presence``).
    origin: Origin | None = field(default=None, repr=False)

    def judge(self, *, raised: BaseException | None, caller_budget_expired: bool = False) -> str:
        """``ok`` / ``ok_unrated`` (the request's fault) / ``fail`` / ``neutral`` / ``unsent`` (no wire evidence)."""
        if not self.sent:
            return UNSENT
        if self.status is None:
            # Sent and nothing came back: a connect error, a reset, or a hang.
            return NEUTRAL if caller_budget_expired else FAIL
        if self.status == _TOO_MANY_REQUESTS or self.status >= _SERVER_ERROR:
            return FAIL
        if raised is not None and _is_transport_failure(raised):
            # Headers arrived and the body never did.
            return NEUTRAL if caller_budget_expired else FAIL
        if self.status >= 400:
            return OK_UNRATED
        return OK if raised is None else OK_UNRATED


def _is_transport_failure(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (TimeoutError, ConnectionError, httpx.TransportError)):
            return True
        current = current.__cause__ or current.__context__
    return False


_current: ContextVar[WireOutcome | None] = ContextVar("llm_wire_outcome", default=None)


class SendAllowanceSpent(Exception):
    """Raised by the request hook instead of sending: the stage job has used its failed sends (``SendMeter``)."""


@dataclass
class SendMeter:
    """The failed sends of one stage job's run, and how many more it may make.

    A failed send is a request that did not bring back a usable answer: a failed attempt, or a request an SDK
    retried. ``allowance`` is what the job's pause budget has left (``send cap - sends so far``, at most one per run); None is no
    bound. The request hook refuses a request when this run's failed sends, plus the requests the current call
    has already made (each one an SDK retry would supersede), reach it.
    """

    allowance: int | None = None
    failed: int = 0
    # Calls of this run that hold a slot for a request of their own (``LLMGateway`` takes one before an attempt): a request in
    # flight is not yet a failure, but it may become one, so it is counted against the allowance. Without this, calls made
    # concurrently in one run all pass the check before any of them fails and put more requests on the wire than the allowance.
    inflight: int = 0
    _released: asyncio.Event | None = field(default=None, repr=False, compare=False)

    def release_slot(self) -> None:
        self.inflight -= 1
        if self._released is not None:
            self._released.set()

    async def wait_for_release(self) -> None:
        """Wait until a call of this run gives its slot back (a sibling finished, with an answer or a failure)."""
        if self._released is None:
            self._released = asyncio.Event()
        self._released.clear()
        await self._released.wait()

    def remaining(self, in_call: int = 0, others: int = 0) -> int | None:
        """What the allowance has left after this run's failures, the requests of other calls in flight (``others``) and the
        requests the current call has already made (``in_call``)."""
        if self.allowance is None:
            return None
        return max(0, self.allowance - self.failed - others - in_call)


_meter: ContextVar[SendMeter | None] = ContextVar("llm_send_meter", default=None)


@contextlib.contextmanager
def metered(meter: SendMeter) -> Iterator[SendMeter]:
    """Count the failed sends of the calls made inside this block against ``meter``."""
    token = _meter.set(meter)
    try:
        yield meter
    finally:
        _meter.reset(token)


@contextlib.contextmanager
def unmetered() -> Iterator[None]:
    """Requests made inside this block are not a stage job's sends (the gateway's own health probe)."""
    token = _meter.set(None)
    try:
        yield
    finally:
        _meter.reset(token)


def current_meter() -> SendMeter | None:
    return _meter.get()


def admit_request() -> None:
    """Raise ``SendAllowanceSpent`` when the request about to leave would take its job past its allowance."""
    meter = _meter.get()
    if meter is None or meter.allowance is None:
        return
    outcome = _current.get()
    # This call's own slot is one of ``inflight``; the others are its siblings' requests.
    if meter.remaining(outcome.requests if outcome is not None else 0, max(0, meter.inflight - 1)) == 0:
        if outcome is not None:
            outcome.allowance_refused = True
        raise SendAllowanceSpent("the stage job has used its sends; this request was not sent")


@contextlib.contextmanager
def wire_scope() -> Iterator[WireOutcome]:
    """Collect the wire events of the call made inside this block."""
    outcome = WireOutcome()
    token = _current.set(outcome)
    try:
        yield outcome
    finally:
        _current.reset(token)


def refused_by_allowance(exc: BaseException) -> bool:
    """Whether ``exc`` (or a cause) is the stage job's send allowance refusing a request before it was sent. That is the job's
    refusal, not one image's or one batch's: callers that turn a failure into a per-item result must let it through."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, SendAllowanceSpent):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def open_scope() -> tuple[WireOutcome, Any]:
    """``wire_scope`` for a caller that cannot indent its code under a ``with``: pair with ``close_scope``."""
    outcome = WireOutcome()
    return outcome, _current.set(outcome)


def close_scope(token: Any) -> None:  # noqa: ANN401
    with contextlib.suppress(ValueError):  # a token from another context (a task that moved loops) cannot be reset
        _current.reset(token)


def charge_failed_sends(count: int) -> None:
    """Add ``count`` failed requests to the stage job's send meter, when the call runs inside one."""
    meter = _meter.get()
    if meter is not None and count > 0:
        meter.failed += count


def current_wire() -> WireOutcome | None:
    return _current.get()


_counter: ContextVar[Any] = ContextVar("llm_wire_request_counter", default=None)
_count_lock = threading.Lock()


@contextlib.contextmanager
def count_requests(counter: Any) -> Iterator[Any]:  # noqa: ANN401 - anything with an int ``wire_requests``
    """Add every request the hooks see inside this block to ``counter.wire_requests`` (a ticket, or a floor count).

    The count is independent of ``wire_scope``: a caller's own scope keeps judging its call, and this one only counts. A hop to a
    thread that copies the context is counted: ``asyncio.to_thread`` does so itself, while ``loop.run_in_executor(None, fn)`` does
    not and needs ``contextvars.copy_context().run`` (``run_in_executor(None, ctx.run, fn)``). A request sent from a bare
    ``ThreadPoolExecutor`` worker is not counted, so a call that fans out that way is charged its expected cost and no more."""
    token = _counter.set(counter)
    try:
        yield counter
    finally:
        _counter.reset(token)


def _count_request() -> None:
    counter = _counter.get()
    if counter is not None:
        with _count_lock:  # a fan-out sends from several threads at once
            counter.wire_requests += 1


def note_request_sent() -> None:
    with contextlib.suppress(Exception):
        _count_request()
    outcome = _current.get()
    if outcome is not None:
        outcome.sent = True
        outcome.requests += 1
        # A new request supersedes the last answer: an SDK retry decides the call's outcome.
        outcome.status = None


def forget_last_request() -> None:
    """Drop this call's last request from its wire evidence: the provider refused it for its shape, and the caller sends
    it again changed. Without this the gateway would settle it as a failed send once the call succeeds."""
    outcome = _current.get()
    if outcome is None or outcome.requests == 0:
        return
    outcome.requests -= 1
    if outcome.responses and outcome.statuses:
        outcome.responses -= 1
        outcome.statuses.pop()
    outcome.status = outcome.statuses[-1] if outcome.statuses else None
    outcome.sent = outcome.requests > 0


def note_response(status: int, retry_after: float | None = None) -> None:
    outcome = _current.get()
    if outcome is not None:
        outcome.status = status
        outcome.responses += 1
        outcome.statuses.append(status)
        outcome.retry_after = retry_after


def note_rate_hints(headers: Any) -> None:  # noqa: ANN401 - any mapping of header names to values
    outcome = _current.get()
    if outcome is not None and (hints := parse_rate_hints(lambda name: _header(headers, name))) is not None:
        outcome.rate_hints = hints


def _header(headers: Any, name: str) -> Any:  # noqa: ANN401 - any mapping of header names to values
    """``headers[name]`` whatever the case of its key (httpx and requests headers are case-insensitive; a plain dict is not)."""
    value = headers.get(name)
    if value is None and hasattr(headers, "items"):
        for key, candidate in headers.items():
            if isinstance(key, str) and key.lower() == name:
                return candidate
    return value


def parse_retry_after(headers: Any) -> float | None:  # noqa: ANN401 - any mapping of header names to values
    """Seconds a provider asks to wait (``retry-after-ms``, else ``retry-after`` in seconds), or None.

    The header is untrusted input: only a finite, non-negative number is accepted, and it is clamped to
    ``MAX_RETRY_AFTER_S``. An HTTP-date, a NaN, an infinity or a malformed value is ignored (the gateway then waits by
    its own jitter).
    """
    for name, scale in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        try:
            raw = _header(headers, name)
            if raw is None:
                continue
            value = clamp_retry_after(float(raw) / scale)
        except (TypeError, ValueError, AttributeError):
            continue
        if value is not None:
            return value
    return None


def note_error(name: str) -> None:
    outcome = _current.get()
    if outcome is not None:
        outcome.error = name


def cap_connect_timeout(request: httpx.Request, cap: float = CONNECT_TIMEOUT_CAP_S) -> None:
    """Whatever per-request timeout the SDK computed, connecting never takes longer than ``cap``."""
    timeout = request.extensions.get("timeout")
    if isinstance(timeout, dict):
        connect = timeout.get("connect")
        timeout["connect"] = cap if connect is None else min(connect, cap)
    else:
        request.extensions["timeout"] = {"connect": cap, "read": None, "write": None, "pool": None}


_CREDENTIAL_HEADERS = ("authorization", "api-key", "x-api-key", "x-goog-api-key")
WATCH_MARKER = "_pipeshub_watch_hook"

_watcher: Callable[[Origin, float | None], None] | None = None


def watch_requests(watcher: Callable[[Origin, float | None], None] | None) -> None:
    """Call ``watcher`` with each model request of this process (its origin, None), and again with the ``Retry-After`` (0 when
    not said) when the provider answers 429. One per process; None stops it."""
    global _watcher  # noqa: PLW0603 - set once at start-up
    _watcher = watcher


def _origin_of(request: httpx.Request) -> Origin | None:
    if "embed" in request.url.path.rsplit("/", 1)[-1].lower():
        return None  # embedding models have a limit of their own
    address = f"{request.url.host}:{request.url.port or ''}"
    return address, "|".join(f"{name}={request.headers[name]}" for name in _CREDENTIAL_HEADERS if name in request.headers)


def _watch_request(request: httpx.Request) -> None:
    outcome = _current.get()
    if outcome is None and _watcher is None:
        return
    origin = _origin_of(request)
    if outcome is not None:
        outcome.origin = origin
    if _watcher is not None and origin is not None:
        _watcher(origin, None)


def _watch_response(response: httpx.Response) -> None:
    if (
        _watcher is not None and response.status_code == _TOO_MANY_REQUESTS
        and (origin := _origin_of(response.request)) is not None
    ):
        _watcher(origin, parse_retry_after(response.headers) or 0.0)


async def _async_watch_request(request: httpx.Request) -> None:
    with contextlib.suppress(Exception):
        _watch_request(request)


async def _async_watch_response(response: httpx.Response) -> None:
    with contextlib.suppress(Exception):
        _watch_response(response)


def watch_client(sdk_client: Any) -> None:  # noqa: ANN401 - SDK clients are duck-typed across providers
    """Report the requests of an SDK client that no model built by ``aimodels`` holds. Nothing happens while nobody watches."""
    client = getattr(sdk_client, "_client", None)
    if (
        _watcher is None or not isinstance(client, httpx.AsyncClient) or has_wire_hook(client)
        or getattr(client, WATCH_MARKER, False) is True
    ):
        return
    hooks = client.event_hooks
    hooks["request"] = [*hooks.get("request", []), _async_watch_request]
    hooks["response"] = [*hooks.get("response", []), _async_watch_response]
    client.event_hooks = hooks
    setattr(client, WATCH_MARKER, True)


def _request_hook(request: httpx.Request) -> None:
    admit_request()
    with contextlib.suppress(Exception):
        _watch_request(request)
    with contextlib.suppress(Exception):
        note_request_sent()
        cap_connect_timeout(request)


def _wants_usage(response: httpx.Response) -> bool:
    """An embeddings response under a counter: it is tallied, with the provider's count or as unreported."""
    return _counter.get() is not None and response.request.url.path.endswith("/embeddings")


def _note_usage(body: bytes | None) -> None:
    """Add the provider's own count of the tokens it was sent (``usage.prompt_tokens``) to the counter in scope, when it has a
    ``wire_tokens`` field: the bucket charged an estimate, and this is what the provider's limit is judged on. A response without a
    count (``body`` None: not a 200, or its body could not be read) is tallied in ``wire_unreported``, so the settle keeps that
    request's share of the charge: every counted request lands on one side or the other."""
    counter = _counter.get()
    if counter is None or not hasattr(counter, "wire_tokens"):
        return
    used = None
    with contextlib.suppress(Exception):
        if body is None:
            raise ValueError("no body")
        # The count sits after the vectors: read only that object, not a body of megabytes of base64 on the event loop.
        at = body.rfind(b'"usage"')
        if at >= 0:
            start = body.index(b"{", at)
            usage, _end = json.JSONDecoder().raw_decode(body[start:].decode("utf-8", "ignore"))
            used = usage.get("prompt_tokens", usage.get("total_tokens"))
    with _count_lock:
        if isinstance(used, int) and not isinstance(used, bool) and used >= 0:
            counter.wire_tokens = (counter.wire_tokens or 0) + used
        else:
            counter.wire_unreported += 1


def _response_hook(response: httpx.Response) -> None:
    with contextlib.suppress(Exception):
        note_response(response.status_code, parse_retry_after(response.headers))
        note_rate_hints(response.headers)
    with contextlib.suppress(Exception):
        _watch_response(response)
    with contextlib.suppress(Exception):
        if _wants_usage(response):
            body = None
            if response.status_code == 200:
                with contextlib.suppress(Exception):
                    body = response.read()
            _note_usage(body)


async def _async_request_hook(request: httpx.Request) -> None:
    _request_hook(request)


async def _async_response_hook(response: httpx.Response) -> None:
    with contextlib.suppress(Exception):
        note_response(response.status_code, parse_retry_after(response.headers))
        note_rate_hints(response.headers)
    with contextlib.suppress(Exception):
        _watch_response(response)
    with contextlib.suppress(Exception):
        if _wants_usage(response):
            body = None
            if response.status_code == 200:
                with contextlib.suppress(Exception):
                    body = await response.aread()
            _note_usage(body)


def has_wire_hook(client: Any) -> bool:  # noqa: ANN401 - SDK clients are duck-typed across providers
    return getattr(client, WIRE_MARKER, False) is True


def install_wire_hook(client: httpx.Client | httpx.AsyncClient) -> bool:
    """Add the request and response hooks to one httpx client. False when it already has them."""
    if has_wire_hook(client):
        return False
    is_async = isinstance(client, httpx.AsyncClient)
    hooks = client.event_hooks
    hooks["request"] = [*hooks.get("request", []), _async_request_hook if is_async else _request_hook]
    hooks["response"] = [*hooks.get("response", []), _async_response_hook if is_async else _response_hook]
    client.event_hooks = hooks
    setattr(client, WIRE_MARKER, True)
    return True


# ---- finding the clients -------------------------------------------------------------------------

_MAX_DEPTH = 4
# A container bigger than this holds data (embeddings, token ids), not clients.
_MAX_CONTAINER = 64
_ATOMS = (str, bytes, int, float, bool, type(None), type)


def _children(obj: object) -> Iterator[object]:
    """Attribute values of ``obj`` read without calling properties (no lazy build, no I/O)."""
    for source in (getattr(obj, "__dict__", None), getattr(obj, "__pydantic_private__", None),
                   getattr(obj, "__pydantic_extra__", None)):
        if isinstance(source, dict):
            yield from list(source.values())
    if isinstance(obj, (list, tuple, set)) and len(obj) <= _MAX_CONTAINER:
        yield from list(obj)
    elif isinstance(obj, dict) and len(obj) <= _MAX_CONTAINER:
        yield from list(obj.values())


def _hops(obj: object) -> int:
    """Depth one step from ``obj`` costs. A transparent wrapper (a rate-limiting embeddings client) only forwards to what it
    wraps, so looking through it is free: a client reached unwrapped is still reached once it is wrapped."""
    return 0 if getattr(type(obj), "wire_transparent", False) else 1


def find_http_clients(model: object, max_depth: int = _MAX_DEPTH) -> list[httpx.Client | httpx.AsyncClient]:
    """Every httpx client reachable from ``model`` within ``max_depth`` attribute hops.

    Reaches the SDK clients (``root_client``, ``_client``), google-genai's
    ``_api_client._async_httpx_client`` and groq's ``client._client._client``.
    """
    # The known paths first: they build the SDK clients that LangChain creates lazily (Anthropic's
    # ``_client`` is a cached property), which a walk of the instance dict cannot see.
    found: list[httpx.Client | httpx.AsyncClient] = list(iter_http_clients(model))
    seen: set[int] = {id(client) for client in found}
    visited: set[int] = set()

    def walk(obj: object, depth: int) -> None:
        if isinstance(obj, _ATOMS) or id(obj) in visited:
            return
        visited.add(id(obj))
        if isinstance(obj, (httpx.Client, httpx.AsyncClient)):
            if id(obj) not in seen:
                seen.add(id(obj))
                found.append(obj)
            return
        if depth >= max_depth:
            return
        hop = _hops(obj)
        for child in _children(obj):
            walk(child, depth + hop)

    walk(model, 0)
    return found


def _boto_clients(model: object) -> list[Any]:
    """botocore clients (``bedrock-runtime``) held by a model or its direct SDK attributes."""
    try:
        from botocore.client import BaseClient
    except ImportError:  # pragma: no cover - botocore is a dependency
        return []
    found: list[Any] = []
    seen: set[int] = set()

    def walk(obj: object, depth: int) -> None:
        if isinstance(obj, _ATOMS) or id(obj) in seen:
            return
        seen.add(id(obj))
        if isinstance(obj, BaseClient):
            found.append(obj)
            return
        if depth >= 2:
            return
        hop = _hops(obj)
        for child in _children(obj):
            walk(child, depth + hop)

    walk(model, 0)
    return found


def _genai_api_clients(model: object) -> list[Any]:
    """google-genai ``BaseApiClient`` objects of a model."""
    try:
        from google.genai._api_client import BaseApiClient
    except ImportError:  # pragma: no cover - google-genai is a dependency
        return []
    found: list[Any] = []
    visited: set[int] = set()

    def walk(obj: object, depth: int) -> None:
        if isinstance(obj, _ATOMS) or id(obj) in visited:
            return
        visited.add(id(obj))
        if isinstance(obj, BaseApiClient):
            found.append(obj)
            return
        if depth >= 3:
            return
        hop = _hops(obj)
        for child in _children(obj):
            walk(child, depth + hop)

    walk(model, 0)
    return found


def route_genai_through_httpx(model: object) -> int:
    """Make google-genai send its async requests through its httpx client.

    With ``aiohttp`` installed (it is a dependency) the SDK sends async requests through aiohttp, where no httpx hook
    sees them: an outage of Gemini would never open the breaker. Handing the SDK its own httpx client as
    ``httpx_async_client`` makes it use that client (``BaseApiClient._use_aiohttp`` is then false), and the hook is on it.
    """
    routed = 0
    for api in _genai_api_clients(model):
        client = getattr(api, "_async_httpx_client", None)
        options = getattr(api, "_http_options", None)
        if client is not None and options is not None and getattr(options, "httpx_async_client", None) is None:
            options.httpx_async_client = client
            routed += 1
    return routed


BOTO_MARKER = "_pipeshub_wire_hook"


def install_boto_hooks(client: Any) -> bool:  # noqa: ANN401 - botocore client
    """Mark the request as sent (``before-send``), record the status (``after-call``) and transport errors
    (``needs-retry``) of a botocore client."""
    if getattr(client, BOTO_MARKER, False) is True:
        return False
    events = client.meta.events

    def before_send(**_: object) -> None:
        admit_request()
        with contextlib.suppress(Exception):
            note_request_sent()

    def after_call(http_response: Any = None, **_: object) -> None:  # noqa: ANN401
        with contextlib.suppress(Exception):
            status = getattr(http_response, "status_code", None)
            if isinstance(status, int):
                note_response(status, parse_retry_after(getattr(http_response, "headers", None) or {}))

    def needs_retry(caught_exception: BaseException | None = None, **_: object) -> None:
        with contextlib.suppress(Exception):
            if caught_exception is not None:
                note_error(type(caught_exception).__name__)

    events.register("before-send", before_send)
    events.register("after-call", after_call)
    events.register("needs-retry", needs_retry)
    setattr(client, BOTO_MARKER, True)
    return True


# Models that make no network call, so there is no provider to be unavailable.
LOCAL_PROVIDERS = frozenset({"default", "huggingFace", "sentenceTransformers"})


def is_observable(model: object) -> bool:
    """Whether the wire hooks see this model's requests: it has clients, and every one of them carries the hook. A client
    that merely exists is not observed (a model built outside ``instrument_model``): its requests would be taken for
    "never sent"."""
    try:
        clients = [*find_http_clients(model), *_boto_clients(model)]
        return bool(clients) and all(has_wire_hook(c) for c in clients)
    except Exception:  # an object graph that cannot be walked is not observable
        return False


def _is_chat_model(model: object) -> bool:
    """A LangChain chat model (a stand-in object in a test is not one). Only chat models go through the
    gateway, so only they are refused when they cannot be observed; an embeddings model is hooked when it can be."""
    from langchain_core.language_models import BaseChatModel

    return isinstance(model, BaseChatModel)


def _in_paid_indexing_workload() -> bool:
    """Whether the model is being built for background (indexing, extraction, parsing) work that spends on a schedule, as
    opposed to a person's chat or an admin check: only there is an unobservable model refused."""
    from app.services.model_identity.call_context import peek_call_context
    from app.services.model_identity.workload import WorkloadClass

    ctx = peek_call_context()
    return ctx is not None and ctx.workload_class is WorkloadClass.BACKGROUND


_unhooked: dict[tuple[str, str], int] = {}
# Models are built on any thread while ``/health`` reads the table from a health thread: a lock, so the read never
# iterates a dict that is growing ("dictionary changed size during iteration").
_unhooked_lock = threading.Lock()


def note_unhooked(provider: str, model: object) -> None:
    key = (provider, type(model).__name__)
    with _unhooked_lock:
        _unhooked[key] = _unhooked.get(key, 0) + 1


def hook_status() -> dict[str, object]:
    """For ``/health``: the models built with no wire hook. Their outages are judged from the exception the wrapper raised
    (the fallback), which misreads some wrappers, so an operator should know which ones they are."""
    with _unhooked_lock:
        snapshot = dict(_unhooked)
    models = [{"provider": p, "model": m, "count": n} for (p, m), n in sorted(snapshot.items())]
    return {"unhooked": models, "warning": bool(models)}


class WireHookError(RuntimeError):
    """A chat model whose requests the gateway cannot observe. It is refused: its outages would never open a breaker."""


def install_wire_hooks(model: Any, provider: str, *, require: Callable[[], bool] | None = None) -> int:  # noqa: ANN401
    """Install the hooks on every client of ``model``. Returns how many clients were hooked (or already were).

    Raises ``WireHookError`` for a chat model of a remote provider that has no client to hook, when built for a paid
    background workload. Elsewhere such a model is allowed and recorded (``hook_status``).
    """
    if provider in LOCAL_PROVIDERS:
        # Nothing to observe, and nothing worth walking (a local model holds tensors).
        logger.info("model %s (%s) runs locally; no wire to observe", type(model).__name__, provider)
        return 0
    clients: list[Any] = [*find_http_clients(model), *_boto_clients(model)]
    route_genai_through_httpx(model)
    hooked = 0
    for client in clients:
        if isinstance(client, (httpx.Client, httpx.AsyncClient)):
            install_wire_hook(client)
            hooked += 1
        else:
            install_boto_hooks(client)
            hooked += 1
    if hooked == 0 and provider not in LOCAL_PROVIDERS:
        if _is_chat_model(model) and (require is None or require()) and _in_paid_indexing_workload():
            raise WireHookError(
                f"cannot observe the requests of the {provider!r} model {type(model).__name__}: no HTTP client to hook"
            )
        # Allowed: the gateway falls back to the exception the wrapper raised, and /health says so.
        note_unhooked(provider, model)
        logger.warning(
            "model %s (%s) has no HTTP client to observe; its outages are judged from exceptions", type(model).__name__, provider
        )
    return hooked
