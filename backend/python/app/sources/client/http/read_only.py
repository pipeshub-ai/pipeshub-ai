"""Read-only HTTP for the Box and SharePoint connectors, enforced where each request leaves the process.

Their sync and permission sync only read, and an install may give them read access only. The clients they use
(the Box SDK's requests session, the Microsoft Graph client's middleware, the SharePoint REST httpx client) send
every request through ``ReadOnlyGuard.check``. It lets through GET and HEAD, and the few POSTs that only read
(``READ_ONLY_POSTS``). Anything else is refused before it is sent: it raises ``SourceWriteRefused``, is logged, and
is counted on the guard, so the run fails even when a caller swallows the error (``operation``). However the
code above builds the call (a bound method passed along, ``getattr``, a raw SDK client, a hand-built request), it
cannot write. The static check in ``tests/unit/connectors/test_source_read_only_calls.py`` is the second line.

Widening ``READ_ONLY_POSTS`` lets a write through, so this file has a code owner (``.github/CODEOWNERS``).
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx  # type: ignore
from httpx._utils import get_environment_proxies  # type: ignore
from requests.adapters import HTTPAdapter

from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from requests import PreparedRequest, Response

READ_METHODS = frozenset({"GET", "HEAD"})
BATCH = "batch"
# The only POSTs these connectors may send: (host, path, kind). Each reads and changes nothing at the source.
READ_ONLY_POSTS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("api.box.com", re.compile(r"/oauth2/token"), "token exchange"),
    ("graph.microsoft.com", re.compile(r"/(?:v1\.0|beta)/search/query"), "search query"),
    ("graph.microsoft.com", re.compile(r"/(?:v1\.0|beta)/\$batch"), BATCH),
)

_logger = logging.getLogger(__name__)
_KEPT = 20


class SourceWriteRefused(RuntimeError):
    """A request that could change the source, refused before it was sent."""


# Headers that ask a server to run another method than the one sent. A request carrying one is never a read.
METHOD_OVERRIDES = frozenset({"x-http-method-override", "x-http-method", "x-method-override"})


def _overrides_method(headers: Mapping[str, str] | None) -> bool:
    return any(str(name).strip().lower() in METHOD_OVERRIDES for name in (headers or {}))


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """A JSON object with a key twice reads differently on first-wins and last-wins servers: refuse it."""
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def _batch_reads_only(body: bytes | None) -> bool:
    """Whether a Graph JSON batch holds only GET requests with no method override. A body that is not strict UTF-8
    JSON with unique keys does not."""
    try:
        requests = json.loads((body or b"").decode("utf-8"), object_pairs_hook=_unique_keys).get("requests")
    except (ValueError, AttributeError):
        return False
    return isinstance(requests, list) and bool(requests) and all(
        isinstance(r, dict) and str(r.get("method", "")).upper() == "GET"
        and isinstance(r.get("headers", {}), dict) and not _overrides_method(r.get("headers"))
        for r in requests
    )


def reads_only(method: str, url: str, body: bytes | None, headers: Mapping[str, str] | None = None) -> bool:
    """Whether this request only reads: GET or HEAD, or one of ``READ_ONLY_POSTS`` (a batch of GETs only), and
    carries no method override."""
    if _overrides_method(headers):
        return False
    verb = (method or "").upper()
    if verb in READ_METHODS:
        return True
    if verb != "POST":
        return False
    parts = urlsplit(url)
    for host, path, kind in READ_ONLY_POSTS:
        if parts.scheme == "https" and (parts.hostname or "").lower() == host and path.fullmatch(parts.path):
            return kind != BATCH or _batch_reads_only(body)
    return False


class ReadOnlyGuard:
    """One connector's guard: refuses what does not only read, and counts each refusal so the operation that made it
    fails (``operation``)."""

    def __init__(self, source: str, logger: logging.Logger | None = None) -> None:
        self.source = source
        self.logger = logger or _logger
        # Every refusal since the guard was made, never reset: a nested or concurrent operation cannot clear one.
        self.refusals = 0
        # The latest refusals, for the error an operation raises.
        self.refused: list[str] = []

    def check(self, method: str, url: str, body: bytes | None = None,
              headers: Mapping[str, str] | None = None) -> None:
        """Raise ``SourceWriteRefused`` unless the request only reads. The query is never logged: it may sign."""
        if reads_only(method, url, body, headers):
            return
        parts = urlsplit(url)
        verb = (method or "").upper()
        what = f"{verb} {parts.scheme}://{parts.netloc}{parts.path}"
        self.refusals += 1
        self.refused = [*self.refused[-(_KEPT - 1):], what]
        log_event(self.logger, "source_access.write_refused", level=logging.ERROR,
                  source=self.source, method=verb, host=parts.netloc, path=parts.path)
        raise SourceWriteRefused(f"{self.source} is read-only here; refused {what}")

    def raise_if_refused(self, since: int = 0) -> None:
        """Fail an operation if anything was refused after ``since`` (``refusals`` when it began), even if the code
        that sent it caught the refusal."""
        if self.refusals > since:
            raise SourceWriteRefused(
                f"{self.source}: {self.refusals - since} request(s) that are not reads were refused: {self.refused[-1]}"
            )

    @contextmanager
    def operation(self) -> Iterator[int]:
        """A sync run, a reindex or a stream: it fails if anything was refused while it ran, even if a caller caught
        the refusal. Yields ``refusals`` at its start. A body that raised keeps its own error."""
        since = self.refusals
        yield since
        self.raise_if_refused(since)

    def httpx_transport(self, inner: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncBaseTransport:
        return _ReadOnlyTransport(self, inner or httpx.AsyncHTTPTransport())

    def httpx_client(self, **kwargs: object) -> httpx.AsyncClient:
        """An ``httpx.AsyncClient`` whose every request passes this guard, by its pool or by the proxy the environment
        names (HTTPS_PROXY, NO_PROXY): httpx reads those only when it builds the transport itself, so the proxy
        transports are built here, each behind the guard."""
        proxies = get_environment_proxies() if kwargs.get("trust_env", True) else {}
        mounts = {pattern: None if url is None else self.httpx_transport(httpx.AsyncHTTPTransport(proxy=url))
                  for pattern, url in proxies.items()}
        return httpx.AsyncClient(transport=self.httpx_transport(), mounts=mounts, **kwargs)  # type: ignore[arg-type]

    def requests_adapter(self, inner: HTTPAdapter | None = None) -> HTTPAdapter:
        """A requests adapter that checks each request, then sends it through ``inner`` (a new pool by default)."""
        return _ReadOnlyAdapter(self, inner or HTTPAdapter())


def httpx_body(request: httpx.Request) -> bytes | None:
    try:
        return request.content
    except httpx.RequestNotRead:
        return None


class _ReadOnlyTransport(httpx.AsyncBaseTransport):
    def __init__(self, guard: ReadOnlyGuard, inner: httpx.AsyncBaseTransport) -> None:
        self._guard, self._inner = guard, inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._guard.check(request.method, str(request.url), httpx_body(request), request.headers)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class _ReadOnlyAdapter(HTTPAdapter):
    """A requests adapter that checks each request, then sends it through ``inner`` (its pool and retries)."""

    def __init__(self, guard: ReadOnlyGuard, inner: HTTPAdapter) -> None:
        super().__init__()
        self._guard, self._inner = guard, inner

    def send(self, request: PreparedRequest, *args: object, **kwargs: object) -> Response:  # type: ignore[override]
        body = request.body.encode() if isinstance(request.body, str) else request.body
        self._guard.check(request.method or "", request.url or "", body if isinstance(body, bytes) else None,
                          request.headers)
        return self._inner.send(request, *args, **kwargs)  # type: ignore[arg-type]

    def close(self) -> None:
        self._inner.close()
        super().close()
