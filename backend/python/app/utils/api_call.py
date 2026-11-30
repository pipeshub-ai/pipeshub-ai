import asyncio
import errno
import hashlib
import json
import os
import tempfile

import aiohttp  # type: ignore
from tenacity import (  # type: ignore
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.error.stream_errors import SOURCE_REFUSAL_HEADER
from app.exceptions.non_retryable import NonRetryableError
from app.services.base_client import parse_retry_after
from app.utils.request_context import inject_request_headers

# 4xx responses that *are* worth retrying — caller may be rate-limited
# (429) or the upstream timed out servicing the request (408). Every
# other 4xx is a permanent client error (404 deleted, 403 forbidden,
# 400 malformed) and retrying just burns ~25s of exponential backoff
# for a result that cannot change.
_RETRYABLE_4XX_STATUSES = {408, HttpStatusCode.TOO_MANY_REQUESTS.value}

_MAX_ATTEMPTS = 3
_MAX_RETRY_WAIT_SECONDS = 15


class ResponseTooLargeError(NonRetryableError):
    """A response larger than the caller will hold: refused for its size, never retried."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"The response is larger than {limit} bytes")
        self.limit = limit


_LIMITED_READ_CHUNK = 1024 * 1024


async def read_limited(response: aiohttp.ClientResponse, max_bytes: int) -> bytes:
    """*response*'s body, stopping with ResponseTooLargeError once it passes *max_bytes*."""
    length = response.headers.get("Content-Length")
    if length is not None and length.isdigit() and int(length) > max_bytes:
        raise ResponseTooLargeError(max_bytes)
    body = bytearray()
    async for chunk in response.content.iter_chunked(_LIMITED_READ_CHUNK):
        body.extend(chunk)
        if len(body) > max_bytes:
            raise ResponseTooLargeError(max_bytes)
    return bytes(body)


SPOOL_MEMORY_BYTES = 8 * 1024 * 1024  # a verified download stays in memory up to this, and goes to a file past it


def _spool_dir() -> str | None:
    """Where a download that outgrows memory is spooled: ``PIPESHUB_DOWNLOAD_TMPDIR``, else the service's data folder when it exists, else the system's."""
    chosen = os.environ.get("PIPESHUB_DOWNLOAD_TMPDIR")
    if chosen:
        return chosen
    data = os.path.join(os.environ.get("PIPESHUB_DATA_DIR", "/data/pipeshub"), "tmp")
    try:
        os.makedirs(data, mode=0o700, exist_ok=True)
        if os.stat(data).st_uid == os.getuid():
            os.chmod(data, 0o700)  # whatever the umask said: the spooled bodies are private to this service
        return data
    except OSError:
        return None


async def read_verified_to_file(response: aiohttp.ClientResponse, digest: str, max_bytes: int | None = None, spool_bytes: int = SPOOL_MEMORY_BYTES) -> tempfile.SpooledTemporaryFile:
    """The body of *response* in a spooled file (memory up to *spool_bytes*, a file past it), hashed as it arrives off the event loop, and handed back only when
    its length is the declared one and its sha-256 is *digest*; anything else raises ``ContentMismatchError`` (or ``ResponseTooLargeError`` past *max_bytes*) and
    the file is gone. Memory stays flat whatever the size."""
    declared = response.headers.get("Content-Length")
    if max_bytes is not None and declared is not None and declared.isdigit() and int(declared) > max_bytes:
        raise ResponseTooLargeError(max_bytes)
    spool = tempfile.SpooledTemporaryFile(max_size=spool_bytes, dir=_spool_dir())  # noqa: SIM115 - returned to the caller, who closes it
    h, total = hashlib.sha256(), 0
    try:
        async for chunk in response.content.iter_chunked(_LIMITED_READ_CHUNK):
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise ResponseTooLargeError(max_bytes)
            try:
                await asyncio.to_thread(lambda c=chunk: (h.update(c), spool.write(c)))
            except OSError as exc:
                if exc.errno in (errno.ENOSPC, errno.EFBIG, errno.EDQUOT):
                    raise SpoolFullError(f"no room to hold the download ({exc.strerror}); free space on {_spool_dir() or 'the temporary folder'}") from exc
                raise
        if declared is not None and declared.isdigit() and int(declared) != total:
            raise ContentMismatchError(f"the body is {total} bytes, not the {declared} its sender declared")
        if h.hexdigest() != digest:
            raise ContentMismatchError(f"the body is not what its sender said (sha-256 {h.hexdigest()[:12]}, expected {digest[:12]})")
        spool.seek(0)
        return spool
    except BaseException:
        spool.close()
        raise


async def download_verified(route: str, token: str, *, max_bytes: int | None = None) -> tempfile.SpooledTemporaryFile:
    """Download *route* into a spooled file that is handed back only once the sender's sha-256 and length have been verified: a caller that can read from a
    file (anything but a parser that needs bytes) never holds the body in memory. The sender must say the digest (``X-Content-SHA256``)."""
    async with aiohttp.ClientSession() as session:
        headers = inject_request_headers({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        async with session.get(route, headers=headers) as response:
            if response.status != HttpStatusCode.SUCCESS.value:
                raise ApiCallError(f"API call to {route} failed with status {response.status}", status_code=response.status)
            digest = (response.headers.get("X-Content-SHA256") or "").strip().lower()
            if not digest:
                raise ContentMismatchError(f"{route} sent no digest to check the body against")
            return await read_verified_to_file(response, digest, max_bytes)


class ApiCallError(Exception):
    """Raised when an upstream HTTP call fails.

    Distinct from generic ``Exception`` so callers (and tenacity) can
    distinguish application-level failures from transport-level retryables.
    Carries ``status_code`` (when known) so callers can branch on the
    upstream HTTP status without parsing the message, and
    ``retry_after_seconds`` when the response said how long to wait.
    ``source_reason`` is set when the answer relayed the source's own refusal
    (``SOURCE_REFUSAL_HEADER``): its detail, written for people.
    """

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
        source_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.source_reason = source_reason


def _source_reason(headers: object, body: str) -> str | None:
    """The detail of an answer marked as the source's refusal, else None."""
    if not hasattr(headers, "get") or headers.get(SOURCE_REFUSAL_HEADER) is None:
        return None
    try:
        detail = json.loads(body).get("detail")
    except (ValueError, AttributeError):
        return None
    return detail if isinstance(detail, str) and detail.strip() else None


class SpoolFullError(NonRetryableError):
    """The disk the download is spooled to is full (or over its limit): one clear error, not a download repeated three times."""


class ContentMismatchError(Exception):
    """A download whose body does not hash to what its sender declared (short, damaged, or another file): it is never parsed or indexed."""


def _should_retry(exc: BaseException) -> bool:
    # A truncated/half-written chunked response is an upstream application
    # bug, not a transient transport error — retrying it just multiplies
    # log spam and delays the real failure surfacing to the caller.
    if isinstance(exc, (aiohttp.ClientPayloadError, ContentMismatchError)):
        return False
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
async def make_api_call(route: str, token: str, *, max_bytes: int | None = None) -> dict:
    """
    Make an API call with the JWT token.

    Args:
        route (str): The route to send the request to
        token (str): The JWT token to use for authentication

    Returns:
        dict: The response from the API
    """
    try:
        async with aiohttp.ClientSession() as session:
            url = route

            headers = inject_request_headers({
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            })

            # Make the request
            async with session.get(url, headers=headers) as response:
                # Check status code FIRST - before reading content
                if response.status != HttpStatusCode.SUCCESS.value:
                    error_text = await response.text()
                    raise ApiCallError(
                        f"API call to {url} failed with status {response.status}: {error_text}",
                        status_code=response.status,
                        retry_after_seconds=parse_retry_after(response.headers.get("Retry-After")),
                        source_reason=_source_reason(response.headers, error_text),
                    )

                content_type = response.headers.get("Content-Type", "").lower()
                digest = (response.headers.get("X-Content-SHA256") or "").strip().lower()

                if digest:
                    # The sender said what the body must hash to: it is read whole, checked, and only then handed on or parsed, so a body that was cut
                    # short, or is not the stored bytes, never reaches a parser whatever a proxy or a middleware did to the stream.
                    spool = await read_verified_to_file(response, digest, max_bytes)  # streamed and hashed: memory stays flat while it arrives
                    try:
                        body = await asyncio.to_thread(spool.read)  # the callers of this function want bytes (a parser's buffer); ``download_verified`` does not
                    finally:
                        spool.close()
                    if "application/json" in content_type:
                        try:
                            return {"is_json": True, "data": json.loads(body)}
                        except ValueError:
                            pass
                    return {"is_json": False, "data": body}

                if max_bytes is not None:
                    # Held to a size: the body is read in chunks and refused once it passes it.
                    body = await read_limited(response, max_bytes)
                    if "application/json" in content_type:
                        try:
                            return {"is_json": True, "data": json.loads(body)}
                        except ValueError:
                            pass
                    return {"is_json": False, "data": body}

                if response.status == HttpStatusCode.SUCCESS.value and "application/json" in content_type:
                    try:
                        data = await response.json()
                        return {"is_json": True, "data": data}
                    except ValueError:
                        # A file served as JSON is not always JSON: Kafka's protocol schemas and
                        # tsconfig.json carry // comments. Hand over its bytes as for any file.
                        return {"is_json": False, "data": await response.read()}
                else:
                    data = await response.read()
                    return {"is_json": False, "data": data}
    except aiohttp.ClientPayloadError:
        # Server committed to 200/chunked and then died mid-stream. Don't
        # retry — surface the real cause unchanged so the upstream handler
        # logs the original parser error (e.g. TransferEncodingError) with
        # its traceback intact.
        raise
    except (ApiCallError, ResponseTooLargeError, ContentMismatchError, SpoolFullError):
        # Re-raise unwrapped; the generic handler below would hide status_code or the size refusal.
        raise
    except Exception as e:
        raise ApiCallError(f"Failed to make API call to {route}: {e}") from e
