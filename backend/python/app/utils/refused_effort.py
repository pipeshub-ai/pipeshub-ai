"""Recovery from a server that refuses the reasoning effort a chat request asks for.

Which efforts a model takes is decided by the server in front of it, not by the model's name. Qwen 3.8 takes
none/default/low/medium/high on Groq, any OpenAI value on Alibaba Cloud, and only low/medium/xhigh from the chat template
its open weights ship with (vLLM, SGLang). So a table of model names can only be a first guess, and the server's own
answer decides: a refused effort is sent again as the nearest one the server takes, and remembered for that address and
model.

It sits on the ``send`` of a model's httpx clients: every caller goes through it (chat, indexing, the settings check),
also behind a proxy, and the client's own hooks (address checks, the AI mode, rate limits) see each request sent.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Final

import httpx

from app.agent_loop_lib.transport.provider_conflicts import API_SHAPE_CONFLICT_MARKERS
from app.services.llm_gateway.wire import forget_last_request
from app.services.model_identity.transport.client_paths import iter_http_clients

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)

EFFORTS: Final = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_FIELD: Final = "reasoning_effort"
_CHAT_PATH: Final = "/chat/completions"
_MARKER: Final = "_pipeshub_refused_effort"
# 500: llama.cpp's answer to an error its chat template raises.
_REFUSAL_STATUSES: Final = frozenset({400, 422, 500})
_MAX_RESENDS: Final = 3
# A server that is upgraded, or given another template, is asked again within a day.
_REMEMBERED_S: Final = 24 * 60 * 60
_MAX_REMEMBERED: Final = 1024

_NAMES_EFFORT: Final = re.compile(r"reasoning[ _.-]?effort")
_VALUE: Final = re.compile(rf"\b({'|'.join(EFFORTS)})\b")
# What precedes the accepted values: "Supported types are …" (vLLM), "Supported values are: …" (OpenAI), "Input should
# be …" (pydantic), "must be one of …".
_LIST_START: Final = re.compile(r"\b(supported|allowed|permitted|accepted|valid|one of|should be|must be|expected)\b")
_LIST_CHARS: Final = 300
# The same list with its values whole, for people to read: "deeper", "x-high".
_ITEM: Final = r"['\"`]?[A-Za-z0-9](?:[\w.-]{0,30}[A-Za-z0-9])?['\"`]?(?:\s*\(default\))?"
_SHOWN_LIST: Final = re.compile(
    rf"{_LIST_START.pattern}\s*(?:reasoning[ _.-]?efforts?\s*)?(?:(?:values|types|efforts|levels|options)\b\s*)?"
    rf"(?:(?:are|is|be)\b\s*)?:?\s*(?:one of\b:?\s*)?[\[(]?\s*"
    rf"(?P<items>{_ITEM}(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+|\s*\|\s*){_ITEM})*)",
    re.IGNORECASE,
)
_ANNOUNCED: Final = re.compile(r"\b(values|types|efforts|levels|options|one of|must be|should be)\b|:", re.IGNORECASE)
# A server may answer with a page of any size, and matching a list takes far longer on long text or runs of spaces.
_SHOWN_CHARS: Final = 2000
_SHOWN_ITEM: Final = re.compile(
    r"(?:^|[\s,|'\"`])(?!(?:and|or)\s)(?P<value>[A-Za-z0-9](?:[\w.-]{0,30}[A-Za-z0-9])?)(?=$|[\s,|'\"`(])",
    re.IGNORECASE,
)
_REFUSES_FIELD: Final = re.compile(
    r"unsupported parameter|unrecognized|unknown|unexpected keyword|extra (inputs|fields)|not permitted|not support"
)
# A strict server's words for a field it does not know, which may leave out the field's name.
_UNKNOWN_FIELD: Final = re.compile(
    r"(unsupported|unknown|unrecognized)( request)? (parameter|argument|field)|unexpected keyword|extra (inputs|fields)"
)
# "Reasoning is mandatory for this endpoint and cannot be disabled." (OpenRouter), "Disabling thinking is not supported."
# (the chat template of Qwen 3.8 2.4T, which always thinks).
_MUST_THINK: Final = re.compile(
    r"(reasoning|thinking)\b.{0,60}\b(mandatory|required|disabled|turned off)|(disabling|turning off) (reasoning|thinking)"
)


def _nearest(asked: str, accepted: set[str]) -> str | None:
    """The accepted effort closest to the asked one. Of two as close, the higher for high and above, else the lower.
    ``none`` only when it was asked for: it turns thinking off."""
    if asked != "none":
        accepted = accepted - {"none"}
    at = EFFORTS.index(asked)
    up = at >= EFFORTS.index("high")
    ranked = sorted(accepted, key=lambda e: (abs(EFFORTS.index(e) - at), (EFFORTS.index(e) < at) == up))
    return ranked[0] if ranked else None


def _listed(text: str) -> set[str]:
    """The efforts a refusal says the server takes."""
    start = _LIST_START.search(text)
    return set(_VALUE.findall(text[start.end():start.end() + _LIST_CHARS])) if start else set()


def accepted_efforts(refusal: str) -> list[str] | None:
    """The values a server's answer says it takes, in its own words and order, or ``None`` when the answer is not about
    the effort. Only to show: a value of the server's own has no neighbours to choose among."""
    refusal = " ".join(refusal[:_SHOWN_CHARS].split())
    if not _NAMES_EFFORT.search(refusal.lower()):
        return None
    for listing in _SHOWN_LIST.finditer(refusal):
        shown = [item["value"] for item in _SHOWN_ITEM.finditer(listing["items"])]
        # A lone bare word is a value only where one is announced ("values are x-high.") and nothing follows it:
        # "supported by this model" goes on.
        announced = _ANNOUNCED.search(refusal[listing.start():listing.start("items")])
        alone = announced and refusal[listing.end():listing.end() + 1] in ("", ".", ";", ")", "]")
        if len(shown) > 1 or listing["items"][0] in "'\"`" or alone:
            return shown
    # Not the "high" of a server's own "x-high".
    whole = {word.strip(".") for word in re.findall(r"[\w.-]+", refusal.lower())}
    return sorted(_listed(refusal.lower()) & whole, key=EFFORTS.index)


class _Remembered:
    """What each server took instead of an effort it refused; ``None``: the request without one. Kept for this process:
    a new one learns it again from a refusal, which costs no tokens."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._taken: dict[tuple[str, str, str], tuple[str | None, float]] = {}

    def get(self, key: tuple[str, str, str]) -> str | None:
        """The effort to send for ``key``: the asked one until a refusal taught another."""
        with self._lock:
            taken, until = self._taken.get(key, (key[2], 0.0))
        return taken if until > time.monotonic() else key[2]

    def put(self, key: tuple[str, str, str], effort: str | None) -> None:
        with self._lock:
            self._taken.pop(key, None)
            while len(self._taken) >= _MAX_REMEMBERED:
                self._taken.pop(next(iter(self._taken)))
            self._taken[key] = (effort, time.monotonic() + _REMEMBERED_S)

    def forget(self, key: tuple[str, str, str]) -> None:
        with self._lock:
            self._taken.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._taken.clear()


REMEMBERED: Final = _Remembered()


class _EffortCall:
    """One chat request that names an effort, through its refusals."""

    def __init__(self, request: httpx.Request, body: dict[str, Any], key: tuple[str, str, str]) -> None:
        self._original = request
        self._body = body
        self._key = key
        self._asked = key[2]
        self._known = self._sent = REMEMBERED.get(key)
        self._refused: set[str] = set()
        self._resends = 0

    @classmethod
    def of(cls, request: httpx.Request) -> _EffortCall | None:
        if request.method != "POST" or not request.url.path.rstrip("/").endswith(_CHAT_PATH):
            return None
        try:
            content = request.content
            if b'"reasoning_effort"' not in content:
                return None
            body = json.loads(content)
        except (httpx.RequestNotRead, ValueError):
            return None
        effort = body.get(_FIELD) if isinstance(body, dict) else None
        if effort not in EFFORTS:
            return None
        address = str(request.url.copy_with(query=None, fragment=None, username=None, password=None))
        key = (address, str(body.get("model") or ""), effort)
        if _as_asked.get():
            REMEMBERED.forget(key)  # the server is being asked again
            return None
        return cls(request, body, key)

    def request(self) -> httpx.Request:
        if self._sent == self._asked:
            return self._original
        body = dict(self._body)
        if self._sent is None:
            del body[_FIELD]
        else:
            body[_FIELD] = self._sent
        content = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        headers = httpx.Headers(self._original.headers)
        headers["content-length"] = str(len(content))
        return httpx.Request(
            self._original.method, self._original.url, headers=headers, content=content,
            extensions=dict(self._original.extensions),
        )

    def resend(self, response: httpx.Response) -> bool:
        """Whether to send ``request()`` again after ``response``, whose body has been read."""
        if self._sent is None or self._resends >= _MAX_RESENDS:
            return False
        self._refused.add(self._sent)
        text = response.text.lower()
        instead = self._instead(text)
        if instead is not None:
            self._sent = instead
        elif self._asked == "none" and (_NAMES_EFFORT.search(text) or _UNKNOWN_FIELD.search(text)):
            self._sent = None  # no thinking was asked for, not a setting the server must have
        else:
            return False
        self._resends += 1
        forget_last_request()  # a refusal recovered from is not a failed send
        return True

    def answer(self, first: httpx.Response | None, last: httpx.Response) -> httpx.Response:
        """What the caller gets: when no effort was taken, the refusal of the one that was asked for."""
        if last.is_success:
            self._remember()
        elif first is not None and last.status_code in _REFUSAL_STATUSES and _NAMES_EFFORT.search(last.text.lower()):
            return first
        return last

    def _instead(self, text: str) -> str | None:
        if any(marker in text for marker in API_SHAPE_CONFLICT_MARKERS):
            return None  # the transports' to recover from: tools and effort together, not the effort's value
        if self._asked == "none" and self._sent == "none" and _MUST_THINK.search(text):
            return "low"
        if not _NAMES_EFFORT.search(text):
            return None
        listed = _listed(text)
        if listed - self._refused:
            return _nearest(self._asked, listed - self._refused)
        # "… does not support reasoning_effort 'high'" can mean the field or the value: with the value named, others are tried.
        names_value = re.search(rf"\b{self._sent}\b", text) is not None
        if self._asked == "none" or (_REFUSES_FIELD.search(text) and not names_value):
            return None  # it takes no effort at all
        return _nearest(self._asked, {"low", "medium", "high", "xhigh"} - self._refused)

    def _remember(self) -> None:
        if self._sent == self._known:
            return
        REMEMBERED.put(self._key, self._sent)
        logger.info(
            "model_effort.refused: %s takes reasoning effort %s in place of %s for model %s",
            self._original.url.host, self._sent or "(not sent)", self._asked, self._key[1],
        )


_as_asked: Final[ContextVar[bool]] = ContextVar("reasoning_effort_as_asked", default=False)


@contextmanager
def without_substitutes() -> Iterator[None]:
    """Send every effort exactly as asked, so that a server's refusal is seen: for checking an effort someone typed."""
    token = _as_asked.set(True)
    try:
        yield
    finally:
        _as_asked.reset(token)


_installing: Final = threading.Lock()


def _install(client: httpx.Client | httpx.AsyncClient) -> None:
    # Models are built on worker threads and can share a client; wrapped twice, one call would get two sets of resends.
    with _installing:
        if not getattr(client, _MARKER, False):
            _wrap_send(client)
            setattr(client, _MARKER, True)


def _wrap_send(client: httpx.Client | httpx.AsyncClient) -> None:
    send = client.send

    async def send_async(request: httpx.Request, **options: Any) -> httpx.Response:  # noqa: ANN401 - httpx's own options
        call = _EffortCall.of(request)
        if call is None:
            return await send(request, **options)  # type: ignore[misc]
        first, response = None, await send(call.request(), **options)  # type: ignore[misc]
        while response.status_code in _REFUSAL_STATUSES:
            await response.aread()
            if not call.resend(response):
                break
            first = first or response
            response = await send(call.request(), **options)  # type: ignore[misc]
        return call.answer(first, response)

    def send_sync(request: httpx.Request, **options: Any) -> httpx.Response:  # noqa: ANN401 - httpx's own options
        call = _EffortCall.of(request)
        if call is None:
            return send(request, **options)  # type: ignore[return-value]
        first: httpx.Response | None = None
        response: httpx.Response = send(call.request(), **options)  # type: ignore[assignment]
        while response.status_code in _REFUSAL_STATUSES:
            response.read()
            if not call.resend(response):
                break
            first = first or response
            response = send(call.request(), **options)  # type: ignore[assignment]
        return call.answer(first, response)

    client.send = send_async if isinstance(client, httpx.AsyncClient) else send_sync  # type: ignore[method-assign]


def recover_refused_efforts(model: Any) -> Any:  # noqa: ANN401 - LangChain models are duck-typed across providers
    """Install the recovery on every httpx client of a chat model. Idempotent; returns ``model``."""
    for client in iter_http_clients(model):
        _install(client)
    return model
