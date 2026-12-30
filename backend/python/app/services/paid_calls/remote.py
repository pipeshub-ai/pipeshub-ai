# ruff: noqa: ANN401
# Payloads, wrapped callables and untyped container objects of other modules pass through here unchanged.
"""``RemotePaidCalls``: the parsing process's side of the interface (HTTP to the trusted core's endpoint).

Per-record rule: whether a record runs remote is decided once, at ``open_run``. A record that opens remote never
switches mid-record: each call retries the endpoint (a 429 within the page's own deadline; another endpoint on a refused
connection), and on exhaustion the record fails with the transient ``PaidCallsUnavailable`` and is requeued.

A **Ready, labelled pod can still refuse connections** while its ``paid_calls_main`` restarts. A refused connection is
therefore a reason to try the next address, never "no endpoints" and never a failure of the record.
"""

from __future__ import annotations

import asyncio
import logging
import random
import socket
import ssl
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

import httpx

from app.exceptions.indexing_exceptions import MultimodalModelNotConfiguredError
from app.exceptions.non_retryable import NonRetryableError
from app.services.paid_calls.grant import GRANT_HEADER
from app.services.paid_calls.interface import (
    GrantContext,
    PageRef,
    PaidCallFailed,
    PaidCallRefused,
    PaidCallsUnavailable,
    PaidCeilingExceeded,
    PathKind,
    RunOutcome,
    RunRef,
    TablePurpose,
    VlmMarkdown,
)
from app.services.paid_calls.run_ref import RUN_REF_HEADER
from app.utils.llm import LLMUnavailableError

if TYPE_CHECKING:
    from app.services.paid_calls.caps import Caps

API_PREFIX = "/paid/v1"
#: Backoff for a 429 or a refused connection, jittered; bounded by the page's deadline.
BACKOFF_BASE_S = 0.25
BACKOFF_CAP_S = 4.0
DEFAULT_PAGE_DEADLINE_S = 300.0
#: How long ``open_run`` tries to find an endpoint that accepts a connection before the record goes legacy.
OPEN_DEADLINE_S = 5.0


class CoreNoMultimodalModel(MultimodalModelNotConfiguredError, NonRetryableError):
    """Core's AI settings hold no model that reads images (the model was removed after the plan was made)."""


class NoEndpoints(Exception):
    """The Service has no ready endpoint at all (every address is gone, not merely restarting)."""


logger = logging.getLogger(__name__)

Resolver = Callable[[], Awaitable[Sequence[str]]]


async def dns_resolver(host: str, port: int) -> list[str]:
    """Every address behind the Service's name (a headless Service lists the ready pods; a ClusterIP lists one)."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos})


#: What each success answer must carry: key -> the type of its value (``object``: any, ``None`` allowed).
_RUN_ANSWER = {"run_ref": str}
_PAGE_ANSWER = {"page_number": int, "markdown": str}
_TABLE_ANSWER = {"answer": object}


def _json(response: httpx.Response, required: dict[str, type] | None = None) -> Any:
    """The body of a success answer. A body that is not JSON, not an object, or without the keys the call needs (with
    values of the right type) is not an answer core gave: a broken middlebox, or a pod and a core of two releases in a roll.
    It is a wait (``PaidCallsUnavailable``), never a ``KeyError`` that a best-effort handler would turn into an empty page
    or a ``None`` that would turn a table into plain text."""
    try:
        body = response.json()
    except (ValueError, httpx.DecodingError) as exc:
        raise PaidCallsUnavailable("paid-call endpoint answered a body that is not JSON") from exc
    if required is None:
        return body
    if not isinstance(body, dict):
        raise PaidCallsUnavailable("paid-call endpoint answered JSON that is not an object")
    for key, kind in required.items():
        if key not in body or (kind is not object and (isinstance(body[key], bool) or not isinstance(body[key], kind))):
            raise PaidCallsUnavailable(f"paid-call endpoint answered without a usable {key!r}")
    return body


#: Core's 503s that are a moment to wait out: unreadable AI settings, an unreachable run store, an identical request still
#: being served (its memo answers the retry), and a 503 with no code (a proxy in front of core).
_WAIT_CODES = ("ai_settings_unavailable", "store_unavailable", "in_flight", "")


def _is_refused(exc: BaseException) -> bool:
    """Any failure that is not a status answer: a refused connection, a reset, every timeout (a Spot kill or a lost node gives
    no reset, only silence) and a body that does not decode (a broken middlebox). The caller tries another address and, at
    the deadline, fails the record transient."""
    return isinstance(exc, httpx.HTTPError)


def _tls_fault(exc: BaseException | None) -> ssl.SSLError | None:
    """The TLS failure behind a failed attempt, or None when it failed for another reason."""
    seen = exc
    for _ in range(6):
        if seen is None or isinstance(seen, ssl.SSLError):
            return seen
        seen = seen.__cause__ or seen.__context__
    return None


def _describe(exc: BaseException | None) -> str:
    """What to say about a failed attempt: the exception's class, and for a TLS failure what the handshake found wrong
    (an expired or mismatched certificate, an unknown authority). Without it every certificate fault reads as a refused
    connection and the operator cannot tell why every record fell back to the legacy path."""
    if exc is None:
        return "at capacity"
    fault = _tls_fault(exc)
    if isinstance(fault, ssl.SSLCertVerificationError):
        return f"{type(exc).__name__}: certificate verification failed: {fault.verify_message}"
    if fault is not None:
        return f"{type(exc).__name__}: tls error: {fault.reason or 'handshake failed'}"
    return type(exc).__name__


class RemotePaidCalls:
    kind = "remote"

    def __init__(
        self, *, base_urls: Callable[[], Awaitable[Sequence[str]]], client: httpx.AsyncClient | None = None,
        page_deadline_s: float = DEFAULT_PAGE_DEADLINE_S, clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, rng: random.Random | None = None,
        tls_server_name: str | None = None,
    ) -> None:
        self._base_urls = base_urls
        #: The configured host name of an HTTPS endpoint whose addresses are dialled directly: its certificate, SNI and
        #: ``Host`` are checked against this name, never the address (a name-only certificate fails for an IP).
        self._tls_server_name = tls_server_name
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=3.0))
        self._deadline_s = page_deadline_s
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._grant: GrantContext | None = None
        self._caps: Caps | None = None
        #: How the calls of this record went, for the metrics and the tests.
        self.connection_refusals = 0
        self.admission_retries = 0

    def plan(self) -> Caps:
        if self._caps is None:
            raise PaidCallRefused("no_caps")
        return self._caps

    # --- transport -----------------------------------------------------------------------------------------------

    def _timeout_within(self, remaining: float) -> httpx.Timeout:
        """The client's timeouts, none of them longer than the time the call has left (at least a moment)."""
        base = self._client.timeout
        left = max(remaining, 0.001)
        return httpx.Timeout(
            connect=min(base.connect, left) if base.connect is not None else left,
            read=min(base.read, left) if base.read is not None else left,
            write=min(base.write, left) if base.write is not None else left,
            pool=min(base.pool, left) if base.pool is not None else left,
        )

    def _dials_by_address(self, base: str) -> bool:
        return self._tls_server_name is not None and base.startswith("https://")

    def _headers_for(self, base: str, headers: dict[str, str]) -> dict[str, str]:
        if not self._dials_by_address(base):
            return headers
        port = httpx.URL(base).port
        return {**headers, "Host": self._tls_server_name if port in (None, 443) else f"{self._tls_server_name}:{port}"}

    def _extensions_for(self, base: str) -> dict[str, Any]:
        return {"sni_hostname": self._tls_server_name} if self._dials_by_address(base) else {}

    async def _discover(self, remaining: float) -> Sequence[str]:
        """The endpoint's addresses, within the call's deadline: a stalled resolver is an unavailable endpoint, not a
        wait past the deadline that holds the parse's admission. Cancelling the caller still cancels the lookup."""
        try:
            return await asyncio.wait_for(self._base_urls(), timeout=max(remaining, 0.001))
        except TimeoutError:
            raise PaidCallsUnavailable("paid-call endpoint discovery did not answer in time", retry_after=BACKOFF_CAP_S) from None

    async def _send(
        self, method_path: str, *, run: RunRef | None, deadline_s: float, opening: bool = False, **request: Any,
    ) -> httpx.Response:
        """One request with the retry rules. Returns the final response (2xx or a non-retried error).

        ``opening``: an empty Service at ``open_run`` is ``NoEndpoints`` (the record has not started: it runs legacy). For
        a record that is already remote an empty Service is only a moment to wait out, like a refused connection."""
        assert self._grant is not None
        headers = {GRANT_HEADER: self._grant.token}
        if run is not None:
            headers[RUN_REF_HEADER] = run.token
        started = self._clock()
        attempt = 0
        last: BaseException | None = None
        while True:
            addresses = list(await self._discover(deadline_s - (self._clock() - started)))
            if not addresses and opening:
                raise NoEndpoints
            self._rng.shuffle(addresses)
            for base in addresses:
                remaining = deadline_s - (self._clock() - started)
                if last is not None and remaining <= 0:
                    # The deadline holds however many addresses are silent: checked before each attempt, and each request
                    # may block for the time left only (the client's own timeout is the ceiling).
                    raise PaidCallsUnavailable(
                        f"paid-call endpoint unavailable ({_describe(last)})", retry_after=BACKOFF_CAP_S,
                    )
                try:
                    response = await self._client.post(
                        f"{base}{method_path}", headers=self._headers_for(base, headers),
                        timeout=self._timeout_within(remaining), extensions=self._extensions_for(base), **request,
                    )
                except Exception as exc:
                    if not _is_refused(exc):
                        raise
                    # This pod is Ready and labelled but its endpoint is not listening (restarting): another address.
                    self.connection_refusals += 1
                    # The last attempt has only the time that is left and can time out for that alone: it does not hide
                    # the TLS fault an earlier one found, which is what the operator has to fix.
                    if not (isinstance(exc, httpx.TimeoutException) and _tls_fault(last)):
                        last = exc
                    continue
                if response.status_code == 429 and _code(response) == "admission":
                    self.admission_retries += 1
                    last = None
                    wait = _retry_after(response)
                    break
                if response.status_code == 503 and _code(response) in _WAIT_CODES:
                    wait = _retry_after(response)
                    last = PaidCallsUnavailable("endpoint answered 503", retry_after=wait)
                    break
                return response
            else:
                wait = None  # every address refused: back off, ask again (the Service may now list a ready pod)
            attempt += 1
            pause = wait if wait is not None else min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** min(attempt, 5)))
            pause = pause * (0.5 + self._rng.random())
            if self._clock() - started + pause > deadline_s:
                raise PaidCallsUnavailable(
                    f"paid-call endpoint unavailable ({_describe(last)})",
                    retry_after=pause,
                )
            await self._sleep(pause)

    # --- the interface -------------------------------------------------------------------------------------------

    async def open_run(self, grant: GrantContext, **fields: Any) -> RunRef:
        """Opens the record's run in core. Raises ``NoEndpoints`` (the Service lists none: the caller makes the whole
        record legacy) or ``PaidCallsUnavailable``. Never returns a half-open run."""
        if grant.caps is None:
            raise PaidCallRefused("no_caps")
        self._grant, self._caps = grant, grant.caps
        body = {
            "refresh": grant.refresh, "refresh_token": grant.refresh_token, "stage_deadline_s": grant.stage_deadline_s,
            "writer": grant.writer, **fields,
        }
        response = await self._send(
            f"{API_PREFIX}/runs", run=None, deadline_s=OPEN_DEADLINE_S, opening=True, json=body,
        )
        _raise_for(response)
        return RunRef(grant.org_id, grant.record_id, grant.content_rev, PathKind.REMOTE, _json(response, _RUN_ANSWER)["run_ref"], grant.jti)

    async def ocr_page(self, run: RunRef, image: bytes, media_type: str, page: PageRef) -> VlmMarkdown:
        response = await self._send(
            f"{API_PREFIX}/ocr/page", run=run, deadline_s=self._deadline_s,
            files={"image": ("page", image, media_type)},
            data={"media_type": media_type, "page_number": str(page.page_number), "attempt": str(page.attempt)},
        )
        _raise_for(response)
        body = _json(response, _PAGE_ANSWER)
        return VlmMarkdown(
            body["page_number"], body["markdown"], truncated=bool(body.get("truncated")),
            resend_possible=bool(body.get("resend_possible")), sent=body.get("sent") is True,
        )

    async def table_model(self, run: RunRef) -> bool:
        """Core acquires the indexing model as the site did; raises what that raised."""
        response = await self._send(f"{API_PREFIX}/table/model", run=run, deadline_s=self._deadline_s, json={})
        _raise_for(response)
        return True

    async def table_purpose(self, run: RunRef, purpose: TablePurpose, variables: dict[str, Any]) -> Any:
        """One cached table call, served in core. The answer is the cache's own encoding (or ``None``)."""
        response = await self._send(
            f"{API_PREFIX}/table/call", run=run, deadline_s=self._deadline_s,
            json={"purpose": purpose.value, "variables": variables},
        )
        _raise_for(response)
        return _json(response, _TABLE_ANSWER)["answer"]

    async def close_run(self, run: RunRef, outcome: RunOutcome) -> None:
        from app.services.paid_cache.orphan import RecordGone

        try:
            response = await self._send(
                f"{API_PREFIX}/runs/close", run=run, deadline_s=OPEN_DEADLINE_S, json={"outcome": outcome.value},
            )
            _raise_for(response)
        except RecordGone:
            raise            # the record was deleted: the caller's own handling of that answer (410) stands
        except Exception:
            # Like today's complete_run/abandon_run: an open manifest left behind expires and a retry finds its keys. The
            # record's own result is what matters, and an error here (a refused close included) must never replace it.
            logger.warning("paid_calls.close_run_failed", exc_info=True)
            return

    async def aclose(self) -> None:
        await self._client.aclose()


def _bad_answer(error_type: str, message: str) -> Exception:
    """The class a site raises for a bad model answer, rebuilt from its name (a closed list: the library tells them apart)."""
    from langchain_core.exceptions import OutputParserException

    from app.utils import streaming
    from app.utils.is_truncated import TruncatedReplyError

    classes: dict[str, type[Exception]] = {
        "TruncatedReplyError": TruncatedReplyError,
        "OversizedNumberError": streaming.OversizedNumberError,
    }
    return classes.get(error_type, OutputParserException)(message)


def _error_of(response: httpx.Response) -> tuple[str, str, dict[str, Any]]:
    """``(code, message, details)`` of an error answer; empty parts for any body that is not core's error shape (a list, a
    string ``error``, a proxy's HTML), so a malformed answer falls to the status rules and never raises here."""
    try:
        body = response.json()
    except ValueError:
        return "", "", {}
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return "", "", {}
    details = error.get("details")
    return str(error.get("code") or ""), str(error.get("message") or ""), details if isinstance(details, dict) else {}


def _code(response: httpx.Response) -> str:
    return _error_of(response)[0]


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return max(0.1, float(response.headers.get("Retry-After", "")))
    except ValueError:
        return None


def _raise_for(response: httpx.Response) -> None:
    """Rebuild core's error as the exception the in-process call would have raised."""
    if response.is_success:
        return
    from app.services.paid_cache.orphan import RecordGone

    code, message, details = _error_of(response)
    if code == "paid_ceiling":
        raise PaidCeilingExceeded(str(details.get("scope") or ""))
    if code == "record_gone":
        raise RecordGone(str(details.get("record_id") or ""), message)
    if code == "llm_unavailable":
        raise LLMUnavailableError(message, sent=bool(details.get("sent", True)), retry_after=details.get("retry_after"))
    if code == "no_multimodal_model":
        raise CoreNoMultimodalModel(message)
    if code == "non_retryable":
        raise NonRetryableError(message)
    if code == "llm_not_configured":
        from app.utils.llm import LLMNotConfiguredError

        raise LLMNotConfiguredError(message)
    if code == "model_answer":
        raise _bad_answer(str(details.get("error_type") or ""), message)
    if code == "unsupported_purpose":
        # A pod of a newer release reached a core that does not know the purpose: a wait, the record lands after the roll.
        raise PaidCallsUnavailable("core does not know this purpose")
    if response.status_code == 410 or code == "run_not_found":
        # Core no longer knows the run (a Redis failover or eviction): not a fact about the record, so the record is requeued.
        raise PaidCallsUnavailable("core no longer holds this run")
    if response.status_code in (401, 403):
        raise PaidCallRefused(str(details.get("reason") or code or "refused"))
    if response.status_code >= 500 and code != "paid_call_failed":
        raise PaidCallsUnavailable(f"paid-call endpoint answered {response.status_code}")
    raise PaidCallFailed(f"{code or response.status_code}: {message}")
