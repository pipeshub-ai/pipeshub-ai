import asyncio
import contextlib
import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

import aiohttp  # type: ignore
from fastapi.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send
from tenacity import (  # type: ignore
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.error.stream_errors import (
    SOURCE_OUTAGE_HEADER,
    SOURCE_PAUSED_SCOPE_CONNECTOR,
    SOURCE_PAUSED_SCOPE_HEADER,
    SOURCE_REFUSAL_HEADER,
    SOURCE_WAIT_HEADER,
    SOURCE_WAIT_SETTLING,
    STREAM_PADDED_HEADER,
)
from app.exceptions.non_retryable import NonRetryableError
from app.services.base_client import parse_retry_after
from app.utils import http_client_events
from app.utils.request_context import inject_request_headers
from app.utils.spool import BodySink, SpoolBodyTooLarge, SpoolFull, SpoolHandle

# 4xx responses that *are* worth retrying — caller may be rate-limited
# (429) or the upstream timed out servicing the request (408). Every
# other 4xx is a permanent client error (404 deleted, 403 forbidden,
# 400 malformed) and retrying just burns ~25s of exponential backoff
# for a result that cannot change.
_RETRYABLE_4XX_STATUSES = {408, HttpStatusCode.TOO_MANY_REQUESTS.value}

_MAX_ATTEMPTS = 3
# Who these calls go to, as ``http.client.request.completed`` names it: a service of this product, by a signed route.
_UPSTREAM = "internal_api"
_MAX_RETRY_WAIT_SECONDS = 15
# A call is held to account for a connection that does not finish and a read that stalls. A body written to a spool file
# (a file being indexed) has no overall limit: a large file from a slow but steady source must finish. A body read into
# memory keeps the 300 s overall limit the session's default used to give it.
_CALL_CONNECT_S = 30.0
_CALL_SOCK_CONNECT_S = 10.0
_CALL_SOCK_READ_S = 120.0
_CALL_TOTAL_S = 300.0


class ResponseTooLargeError(NonRetryableError):
    """A response larger than the caller will hold: refused for its size, never retried."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"The response is larger than {limit} bytes")
        self.limit = limit


_LIMITED_READ_CHUNK = 1024 * 1024


class ContentMismatchError(Exception):
    """A download whose body is not what its sender declared (short, damaged, or another file): it is never parsed or indexed, and never retried."""


def _declared_digest(headers: Mapping[str, str]) -> str | None:
    """The sha-256 the sender says the body hashes to (``X-Content-SHA256``), or None when it said nothing."""
    digest = (headers.get("X-Content-SHA256") or "").strip().lower()
    return digest or None


def _check_body(headers: Mapping[str, str], total: int, hashed: object, digest: str | None) -> None:
    """The body's length is the declared one and its sha-256 is the sender's, else ``ContentMismatchError``. Whatever a proxy or a middleware did to the
    stream, a body cut short or changed never gets past here."""
    declared = _decoded_length(headers)
    if declared is not None and declared != total:
        raise ContentMismatchError(f"the body is {total} bytes, not the {declared} its sender declared")
    if digest is not None and hashed.hexdigest() != digest:  # type: ignore[attr-defined]
        raise ContentMismatchError(f"the body is not what its sender said (sha-256 {hashed.hexdigest()[:12]}, expected {digest[:12]})")  # type: ignore[attr-defined]


async def read_limited(
    response: aiohttp.ClientResponse, max_bytes: int | None, digest: str | None = None, *, stall_s: float | None = None,
) -> bytes:
    """*response*'s body, stopping with ResponseTooLargeError once it passes *max_bytes* (None: no limit).

    With *digest* (the sender's sha-256) the body is hashed as it arrives, off the event loop, and checked with its length at the end.
    *stall_s* is the longest wait for each next chunk, for a session whose own read limit is longer than that."""
    length = response.headers.get("Content-Length")
    if max_bytes is not None and length is not None and length.isdigit() and int(length) > max_bytes:
        raise ResponseTooLargeError(max_bytes)
    body = bytearray()
    hashed = hashlib.sha256()
    chunks = response.content.iter_chunked(_LIMITED_READ_CHUNK)
    while True:
        try:
            async with asyncio.timeout(stall_s):
                chunk = await anext(chunks)
        except StopAsyncIteration:
            break
        body.extend(chunk)
        if max_bytes is not None and len(body) > max_bytes:
            raise ResponseTooLargeError(max_bytes)
        if digest is not None:
            await asyncio.to_thread(hashed.update, chunk)
    if digest is not None:
        _check_body(response.headers, len(body), hashed, digest)
    return bytes(body)


async def _read_spooled(
    response: aiohttp.ClientResponse, max_bytes: int | None, size_hint: int | None, digest: str | None = None,
    *, deadline: float | None = None, stall_s: float | None = None,
) -> object:
    """The body as bytes below the spool threshold, else a ``SpoolHandle`` of the file it was written to.

    *stall_s* is the longest wait for each next chunk, for a session whose own read limit is longer than that.

    aiohttp raises ``ClientPayloadError`` when the body ends short of its Content-Length; the file is removed
    then and the error passes on unchanged (the record's delivery is retried by its consumer)."""
    declared = _decoded_length(response.headers)
    if max_bytes is not None and declared is not None and declared > max_bytes:
        raise ResponseTooLargeError(max_bytes)
    sink = BodySink(size_hint=size_hint)
    hashed = hashlib.sha256()
    try:
        await sink.begin(declared)
        total = 0
        chunks = response.content.iter_chunked(_LIMITED_READ_CHUNK).__aiter__()
        while True:
            # Held in memory (below the threshold, or a spool that could not be opened), the body keeps the overall
            # limit, the wait for its next chunk and for its end included. A body in the spool file has none, so a large
            # file from a slow but steady source finishes.
            in_memory = deadline is not None and sink.handle is None
            cut_at = deadline if in_memory else None
            if stall_s is not None:
                stalled_at = asyncio.get_running_loop().time() + stall_s
                cut_at = stalled_at if cut_at is None else min(cut_at, stalled_at)
            try:
                async with asyncio.timeout_at(cut_at):
                    chunk = await anext(chunks)
            except StopAsyncIteration:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise ResponseTooLargeError(max_bytes)
            if digest is not None:
                await asyncio.to_thread(hashed.update, chunk)
            # Before the write, which may move the body to the spool file: past its limit it never gets there.
            if in_memory and asyncio.get_running_loop().time() > deadline:  # type: ignore[operator]
                raise TimeoutError
            await sink.write(chunk)
            # And after it, while the body is still in memory: a spool that could not be opened falls back to memory
            # inside the write, and an end already received is read next without a wait the limit could cut.
            if deadline is not None and sink.handle is None and asyncio.get_running_loop().time() > deadline:
                raise TimeoutError
        if declared is not None and total != declared:
            raise aiohttp.ClientPayloadError(f"The body ended after {total} of {declared} bytes")
        if digest is not None:
            _check_body(response.headers, total, hashed, digest)
        return sink.finish()
    finally:
        sink.discard()


def _decoded_length(headers: Mapping[str, str]) -> int | None:
    """Content-Length as the length of the body aiohttp hands over, or None when they differ: with a
    Content-Encoding (a proxy that compresses) aiohttp decodes the body, and the header counts the encoded bytes."""
    encoding = (headers.get("Content-Encoding") or "").strip().lower()
    if encoding not in ("", "identity"):
        return None
    length = headers.get("Content-Length")
    return int(length) if length is not None and length.isdigit() else None


class ApiCallError(Exception):
    """Raised when an upstream HTTP call fails.

    Distinct from generic ``Exception`` so callers (and tenacity) can
    distinguish application-level failures from transport-level retryables.
    Carries ``status_code`` (when known) so callers can branch on the
    upstream HTTP status without parsing the message, and
    ``retry_after_seconds`` when the response said how long to wait.
    ``source_reason`` is set when the answer relayed the source's own refusal
    (``SOURCE_REFUSAL_HEADER``): its detail, written for people.
    ``connector_paused`` is set when the answer said the wait holds for the
    whole connector (``SOURCE_PAUSED_SCOPE_HEADER``), not this item alone.
    ``source_outage`` is set when the answer said the source itself failed or
    did not answer (``SOURCE_OUTAGE_HEADER``), not one of PipesHub's services.
    ``settling`` is set when the answer said the item waits for something at the
    source to settle, not for a rate limit (``SOURCE_WAIT_HEADER``).
    """

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
        source_reason: str | None = None,
        *,
        connector_paused: bool = False,
        source_outage: bool = False,
        settling: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.source_reason = source_reason
        self.connector_paused = connector_paused
        self.source_outage = source_outage
        self.settling = settling


class ApiCallTimedOut(ApiCallError):
    """The connection or a read stalled past its limit. A download to the spool (indexing) is not retried here: retries
    seconds apart would only stall again, and the record handler hands the record back to try later. Any other call keeps
    the retries it always had (``retryable``), since its caller has no later try of its own."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


def _source_reason(headers: object, body: str) -> str | None:
    """The detail of an answer marked as the source's refusal, else None."""
    if not hasattr(headers, "get") or headers.get(SOURCE_REFUSAL_HEADER) is None:
        return None
    try:
        detail = json.loads(body).get("detail")
    except (ValueError, AttributeError):
        return None
    return detail if isinstance(detail, str) and detail.strip() else None


def _connector_paused(headers: object) -> bool:
    return hasattr(headers, "get") and headers.get(SOURCE_PAUSED_SCOPE_HEADER) == SOURCE_PAUSED_SCOPE_CONNECTOR


def _source_outage(headers: object) -> bool:
    return hasattr(headers, "get") and headers.get(SOURCE_OUTAGE_HEADER) == "1"


def _settling(headers: object) -> bool:
    return hasattr(headers, "get") and headers.get(SOURCE_WAIT_HEADER) == SOURCE_WAIT_SETTLING


def _should_retry(exc: BaseException) -> bool:
    # A truncated/half-written chunked response is an upstream application
    # bug, not a transient transport error — retrying it just multiplies
    # log spam and delays the real failure surfacing to the caller.
    if isinstance(exc, (aiohttp.ClientPayloadError, ContentMismatchError)):
        return False
    if isinstance(exc, ApiCallTimedOut):
        return exc.retryable
    if isinstance(exc, ApiCallError):
        status = exc.status_code
        if status is None:
            # Transport-level failure with no HTTP status — treat as transient.
            return True
        if 400 <= status < 500 and status not in _RETRYABLE_4XX_STATUSES:
            return False
        # Retries seconds apart cannot outlast a longer Retry-After; they only
        # delay the caller, which can wait it out properly (indexing defers the
        # record until then).
        if (
            status == HttpStatusCode.TOO_MANY_REQUESTS.value
            and exc.retry_after_seconds is not None
            and exc.retry_after_seconds > _MAX_RETRY_WAIT_SECONDS
        ):
            return False
        return True
    # Unknown exception type — let tenacity's default policy decide
    # (here: do not retry, since we only wrap our own errors).
    return False


@retry(
    stop=stop_after_attempt(_MAX_ATTEMPTS),
    wait=wait_exponential(multiplier=1, min=4, max=_MAX_RETRY_WAIT_SECONDS),
    retry=retry_if_exception(_should_retry),
)
async def make_api_call(
    route: str, token: str, *, max_bytes: int | None = None, spool_body: bool = False, size_hint: int | None = None,
    raw_body: bool = False, first_answer_s: Callable[[], float] | None = None,
    wait_longer: Callable[[], bool] | None = None,
) -> dict:
    """
    Make an API call with the JWT token.

    Args:
        route (str): The route to send the request to
        token (str): The JWT token to use for authentication
        max_bytes: refuse a body larger than this (checked against Content-Length first)
        spool_body: a non-JSON body at or above the spool threshold is written to a spool file as it arrives and
            ``data`` is its ``SpoolHandle`` (the caller releases it); below it ``data`` is ``bytes`` as ever.
            A partial file is removed on every failure, including a stream cut short.
        raw_body: the body is the file's own bytes whatever its content type: a file served as ``application/json`` is
            not decoded (decoding drops its line breaks, key order and comments).
        first_answer_s: with ``spool_body``, how long the response headers may take, for an upstream that prepares the
            whole body before it answers: asked at each attempt, since an earlier one used some of the caller's time. The
            limits on the body then count from the headers. None: the read limit.
        wait_longer: with ``first_answer_s``, asked once the read limit has passed with no headers: False ends the call there.

    Returns:
        dict: The response from the API
    """
    # The file is the caller's only once this returns. An error or a cancel while the response and the session close
    # comes after the body was read, so what was read is released here.
    held: list[SpoolHandle] = []
    try:
        return await _call_once(
            route, token, max_bytes, spool_body=spool_body, size_hint=size_hint, held=held, raw_body=raw_body,
            first_answer_s=first_answer_s, wait_longer=wait_longer,
        )
    except BaseException:
        for handle in held:
            handle.release()
        raise


@contextlib.asynccontextmanager
async def _first_answer_limit(
    wait_s: float | None, wait_longer: Callable[[], bool] | None,
) -> AsyncIterator[Callable[[], None]]:
    """Hold the block to *wait_s*, or to the read limit when *wait_longer* refuses there, until the function it gives is
    called (the headers are here). No *wait_s*: no limit of its own."""
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(wait_s) as limit:
        asked = None
        if wait_s is not None and wait_longer is not None:
            asked = loop.call_later(_CALL_SOCK_READ_S, lambda: wait_longer() or limit.reschedule(loop.time()))

        def answered() -> None:
            limit.reschedule(None)
            if asked is not None:
                asked.cancel()

        try:
            yield answered
        finally:
            if asked is not None:
                asked.cancel()


async def _call_once(
    route: str, token: str, max_bytes: int | None, *, spool_body: bool, size_hint: int | None, held: list[SpoolHandle],
    raw_body: bool = False, first_answer_s: Callable[[], float] | None = None,
    wait_longer: Callable[[], bool] | None = None,
) -> dict:
    # A body read into memory is held to the overall limit from the call's start even when the session has none (a
    # download to the spool): an error body, a JSON body, or a body the spool could not take.
    deadline = asyncio.get_running_loop().time() + _CALL_TOTAL_S
    first_wait_s = None if first_answer_s is None else first_answer_s()
    try:
        timeout = aiohttp.ClientTimeout(
            total=None if spool_body else _CALL_TOTAL_S,
            connect=_CALL_CONNECT_S, sock_connect=_CALL_SOCK_CONNECT_S,
            # Never below the body's own limit: a short wait for the headers has a timer of its own (``_first_answer_limit``).
            sock_read=_CALL_SOCK_READ_S if first_wait_s is None else max(first_wait_s, _CALL_SOCK_READ_S),
        )
        async with aiohttp.ClientSession(timeout=timeout) as session:
            url = route

            headers = inject_request_headers({
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            })

            # Make the request
            with http_client_events.request(_UPSTREAM, "GET", library="aiohttp") as call:
                async with _first_answer_limit(first_wait_s, wait_longer) as answered, session.get(url, headers=headers) as response:
                    answered()
                    call.status = response.status
                    stall_s = None  # the session's own read limit
                    if first_wait_s is not None:
                        # The wait for the headers had its own limit: it must not use up the body's, nor be the body's.
                        deadline = asyncio.get_running_loop().time() + _CALL_TOTAL_S
                        stall_s = _CALL_SOCK_READ_S
                    # Check status code FIRST - before reading content
                    if response.status != HttpStatusCode.SUCCESS.value:
                        if response.status == HttpStatusCode.PAYLOAD_TOO_LARGE.value and max_bytes is not None:
                            # The connectors service refused a capped type before relaying it.
                            raise ResponseTooLargeError(max_bytes)
                        async with asyncio.timeout_at(deadline), asyncio.timeout(stall_s):  # an error's body is short
                            error_text = await response.text()
                        raise ApiCallError(
                            f"API call to {url} failed with status {response.status}: {error_text}",
                            status_code=response.status,
                            retry_after_seconds=parse_retry_after(response.headers.get("Retry-After")),
                            source_reason=_source_reason(response.headers, error_text),
                            connector_paused=_connector_paused(response.headers),
                            source_outage=_source_outage(response.headers),
                            settling=_settling(response.headers),
                        )

                    content_type = response.headers.get("Content-Type", "").lower()
                    is_json = "application/json" in content_type and not raw_body
                    digest = _declared_digest(response.headers)  # said by a sender that knows what the body must be (a stored file): checked as it is read

                    if spool_body and not is_json:
                        # A connector still building its answer pads it and caps the time itself; the read limit still holds.
                        padded = response.headers.get(STREAM_PADDED_HEADER) == "1"
                        data = await _read_spooled(
                            response, max_bytes, size_hint, digest, deadline=None if padded else deadline, stall_s=stall_s,
                        )
                        if isinstance(data, SpoolHandle):
                            held.append(data)
                        return {"is_json": False, "data": data}

                    if max_bytes is not None or digest is not None or stall_s is not None:
                        # Held to a size, to a wait for each chunk, or to what its sender says it hashes to: the body is read in chunks, refused once it passes the size, and checked.
                        async with asyncio.timeout_at(deadline):
                            body = await read_limited(response, max_bytes, digest, stall_s=stall_s)
                        if is_json:
                            try:
                                return {"is_json": True, "data": json.loads(body)}
                            except ValueError:
                                pass
                        return {"is_json": False, "data": body}

                    if response.status == HttpStatusCode.SUCCESS.value and is_json:
                        async with asyncio.timeout_at(deadline):
                            try:
                                data = await response.json()
                                return {"is_json": True, "data": data}
                            except ValueError:
                                # A file served as JSON is not always JSON: Kafka's protocol schemas and
                                # tsconfig.json carry // comments. Hand over its bytes as for any file.
                                return {"is_json": False, "data": await response.read()}
                    else:
                        async with asyncio.timeout_at(deadline):
                            data = await response.read()
                        return {"is_json": False, "data": data}
    except aiohttp.ClientPayloadError:
        # Server committed to 200/chunked and then died mid-stream. Don't
        # retry — surface the real cause unchanged so the upstream handler
        # logs the original parser error (e.g. TransferEncodingError) with
        # its traceback intact.
        raise
    except (ApiCallError, ResponseTooLargeError, SpoolFull, SpoolBodyTooLarge, ContentMismatchError):
        # Re-raise unwrapped; the generic handler below would hide status_code or the size refusal.
        raise
    except TimeoutError as e:
        # aiohttp's connect and read limits (ServerTimeoutError, ConnectionTimeoutError) and the overall limit. A call
        # made to the spool is not retried here wherever its body was held: its caller hands the record back instead.
        raise ApiCallTimedOut(f"API call to {route} timed out: {type(e).__name__}", retryable=not spool_body) from e
    except Exception as e:
        raise ApiCallError(f"Failed to make API call to {route}: {e}") from e


_RELAY_CHUNK = 1024 * 1024
# The body of a relayed file is paced by the downstream client (Starlette waits for each send), so no total limit
# applies to it: only the upstream may be held to account, for a connect that does not finish and a read that stalls.
# The same limits as the storage reads in app/services/storage_documents.py.
_RELAY_SOCK_CONNECT_S = 10.0
# The whole connection phase (name resolution, a pooled connection, the socket): with no total, nothing else bounds it.
_RELAY_CONNECT_S = 30.0
_RELAY_SOCK_READ_S = 60.0
# The answers read whole (an error body, the legacy JSON shape): each chunk resets the read stall, so they get an
# overall limit, the 300 s the session's total used to give them. The streamed body has none: the client paces it.
_RELAY_BUFFERED_READ_S = 300.0


async def relay_stored_file(
    route: str,
    token: str,
    *,
    media_type: str,
    headers: Mapping[str, str] | None = None,
    max_bytes: int | None = None,
) -> Response | StreamingResponse:
    """GET *route* and hand its body on in chunks, never holding the whole file.

    A capped type is refused against Content-Length before the first byte is relayed. Once headers are sent a
    status cannot change, so a body that ends short of its Content-Length (or passes the cap) is cut by raising
    in the stream: the caller's connection ends short and its client sees a payload error, a retryable download
    failure, never a complete-looking truncated file. A JSON answer (the legacy ``{"data": [...]}`` shape) is
    still read whole.
    """
    session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(
            total=None, connect=_RELAY_CONNECT_S, sock_connect=_RELAY_SOCK_CONNECT_S, sock_read=_RELAY_SOCK_READ_S,
        ),
        **http_client_events.aiohttp_tracing(_UPSTREAM),
    )
    response: aiohttp.ClientResponse | None = None
    try:
        response = await session.get(
            route,
            headers=inject_request_headers({"Authorization": f"Bearer {token}", "Content-Type": "application/json"}),
        )
        if response.status != HttpStatusCode.SUCCESS.value:
            async with asyncio.timeout(_RELAY_BUFFERED_READ_S):
                error_text = await response.text()
            raise ApiCallError(
                f"API call to {route} failed with status {response.status}: {error_text}",
                status_code=response.status,
                retry_after_seconds=parse_retry_after(response.headers.get("Retry-After")),
                source_reason=_source_reason(response.headers, error_text),
                connector_paused=_connector_paused(response.headers),
                source_outage=_source_outage(response.headers),
                settling=_settling(response.headers),
            )
        declared = _decoded_length(response.headers)
        if max_bytes is not None and declared is not None and declared > max_bytes:
            raise ResponseTooLargeError(max_bytes)
        if "application/json" in response.headers.get("Content-Type", "").lower():
            # The legacy shape is read whole, so a capped type is held to its cap here too (a chunked answer has no length).
            async with asyncio.timeout(_RELAY_BUFFERED_READ_S):
                raw = await read_limited(response, max_bytes) if max_bytes is not None else await response.read()
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = raw
            if isinstance(parsed, dict):
                parsed = parsed.get("data")
            content = bytes(parsed) if isinstance(parsed, list) else parsed
            if not isinstance(content, (bytes, bytearray)):
                content = b""
            await _close(response, session)
            return Response(content=bytes(content), media_type=media_type, headers=dict(headers or {}))
    except BaseException:
        await _close(response, session)
        raise

    closed = False

    async def close_upstream() -> None:
        nonlocal closed
        if not closed:
            closed = True
            await _close(response, session)

    async def body() -> AsyncIterator[bytes]:
        sent = 0
        try:
            async for chunk in response.content.iter_chunked(_RELAY_CHUNK):
                sent += len(chunk)
                if max_bytes is not None and sent > max_bytes:
                    raise ResponseTooLargeError(max_bytes)
                yield chunk
            if declared is not None and sent != declared:
                raise aiohttp.ClientPayloadError(f"The stored file ended after {sent} of {declared} bytes")
        finally:
            await close_upstream()

    out = dict(headers or {})
    if declared is not None:
        out["Content-Length"] = str(declared)
    return _RelayResponse(body(), close_upstream, media_type=media_type, headers=out)


def spooled_response(handle: SpoolHandle, *, media_type: str, headers: Mapping[str, str]) -> StreamingResponse:
    """The file in the spool, handed on in chunks. The answer owns *handle*: it is released however the answer ends."""

    async def body() -> AsyncIterator[bytes]:
        with await asyncio.to_thread(open, handle.path, "rb") as f:
            while chunk := await asyncio.to_thread(f.read, _RELAY_CHUNK):
                yield chunk

    async def release() -> None:
        handle.release()

    return _RelayResponse(body(), release, media_type=media_type, headers={**headers, "Content-Length": str(handle.size)})


class _RelayResponse(StreamingResponse):
    """A streaming answer that closes its upstream however it ends. The body generator's own ``finally`` only runs
    once it has started, and the server sends the headers first: a client that leaves then never starts it."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        close_upstream: Callable[[], Awaitable[None]],
        *,
        media_type: str,
        headers: Mapping[str, str],
    ) -> None:
        super().__init__(content, media_type=media_type, headers=dict(headers))
        self._close_upstream = close_upstream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._close_upstream()


async def _close(response: aiohttp.ClientResponse | None, session: aiohttp.ClientSession) -> None:
    if response is not None:
        response.close()
    await session.close()
