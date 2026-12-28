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
from typing import Any, Final

import httpx

from app.agent_loop_lib.transport.provider_conflicts import API_SHAPE_CONFLICT_MARKERS
from app.services.model_identity.transport.client_paths import iter_http_clients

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
_REFUSES_FIELD: Final = re.compile(
    r"unsupported parameter|unrecognized|unknown|unexpected keyword|extra (inputs|fields)|not permitted|not support"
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
        return cls(request, body, (address, str(body.get("model") or ""), effort))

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
        instead = self._instead(response.status_code, response.text.lower())
        if instead is not None:
            self._sent = instead
        elif self._asked == "none" and response.status_code != 500:
            # No thinking was asked for, not a setting the server must have: any refusal is tried once without it.
            self._sent = None
        else:
            return False
        self._resends += 1
        return True

    def _instead(self, status: int, text: str) -> str | None:
        if any(marker in text for marker in API_SHAPE_CONFLICT_MARKERS):
            return None  # the transports' to recover from: tools and effort together, not the effort's value
        if self._asked == "none" and self._sent == "none" and _MUST_THINK.search(text):
            return "low"
        if not _NAMES_EFFORT.search(text):
            return None
        start = _LIST_START.search(text)
        listed = set(_VALUE.findall(text[start.end():start.end() + _LIST_CHARS])) if start else set()
        if listed - self._refused:
            return _nearest(self._asked, listed - self._refused)
        names_value = re.search(rf"\b{self._sent}\b", text) is not None
        if self._asked == "none" or (_REFUSES_FIELD.search(text) and not names_value):
            return None  # it takes no effort at all
        return _nearest(self._asked, {"low", "medium", "high", "xhigh"} - self._refused)

    def finish(self, response: httpx.Response) -> None:
        if not response.is_success or self._sent == self._known:
            return
        REMEMBERED.put(self._key, self._sent)
        logger.info(
            "model_effort.refused: %s takes reasoning effort %s in place of %s for model %s",
            self._original.url.host, self._sent or "(not sent)", self._asked, self._key[1],
        )


def _install(client: httpx.Client | httpx.AsyncClient) -> None:
    if getattr(client, _MARKER, False):
        return
    send = client.send

    async def send_async(request: httpx.Request, **options: Any) -> httpx.Response:  # noqa: ANN401 - httpx's own options
        call = _EffortCall.of(request)
        if call is None:
            return await send(request, **options)  # type: ignore[misc]
        response = await send(call.request(), **options)  # type: ignore[misc]
        while response.status_code in _REFUSAL_STATUSES:
            await response.aread()
            if not call.resend(response):
                break
            response = await send(call.request(), **options)  # type: ignore[misc]
        call.finish(response)
        return response

    def send_sync(request: httpx.Request, **options: Any) -> httpx.Response:  # noqa: ANN401 - httpx's own options
        call = _EffortCall.of(request)
        if call is None:
            return send(request, **options)  # type: ignore[return-value]
        response: httpx.Response = send(call.request(), **options)  # type: ignore[assignment]
        while response.status_code in _REFUSAL_STATUSES:
            response.read()
            if not call.resend(response):
                break
            response = send(call.request(), **options)  # type: ignore[assignment]
        call.finish(response)
        return response

    client.send = send_async if isinstance(client, httpx.AsyncClient) else send_sync  # type: ignore[method-assign]
    setattr(client, _MARKER, True)


def recover_refused_efforts(model: Any) -> Any:  # noqa: ANN401 - LangChain models are duck-typed across providers
    """Install the recovery on every httpx client of a chat model. Idempotent; returns ``model``."""
    for client in iter_http_clients(model):
        _install(client)
    return model
