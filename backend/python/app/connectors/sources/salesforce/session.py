"""The client under every request the connector sends to Salesforce.

A sync of a large org sends thousands of requests over hours, and no single one of them may end it:

- **The session ended.** Renewing the sign-in ends the session before it, and the planned renewal, another process or an
  admin can do that at any time. The request takes the sign-in that is stored now, or renews it, and is sent once more.
  Requests refused together renew once.
- **No proper answer**: a lost connection, a time-out, a 5xx, too many long requests at once. What only reads is sent
  again after a wait, under the connector's ``ResiliencePolicy``; anything else is sent once.
- **Nothing more to ask**: the day's allowance is used up, the sign-in is refused, or Salesforce stays silent. The later
  requests of that sync get the same answer without being sent, also where a step goes on after a failure.

A sync waits long (``patient``): Salesforce lets a query run for two minutes. A person, or the indexer, waits for one
record; there one more try has to do.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

import httpx

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.failure_notices import renew_access_token
from app.connectors.sources.salesforce.api_errors import (
    ACCOUNT_CHANGED,
    LIMIT_EXCEEDED,
    NO_ANSWER,
    QUERY_TIMEOUT,
    SIGN_IN_NOT_RENEWED,
    TIMED_OUT,
    RequestUnanswered,
    SalesforceRequestFailed,
)
from app.sources.client.http.http_retry import is_retryable_status
from app.sources.client.resilience import RETRYABLE_NETWORK_ERRORS
from app.utils.credential_refresh_log import EVENT_CHECK_FAILED, log_refresh_failure

if TYPE_CHECKING:
    from collections.abc import Generator

    from app.connectors.core.base.connector.connector_service import BaseConnector
    from app.sources.client.http.http_request import HTTPRequest
    from app.sources.client.http.http_response import HTTPResponse
    from app.sources.client.salesforce.salesforce import SalesforceRESTClient

_UNAUTHORIZED = HttpStatusCode.UNAUTHORIZED.value
# Ten seconds more than Salesforce gives a query before it answers QUERY_TIMEOUT itself.
_SYNC_TIMEOUT = httpx.Timeout(130.0, connect=10.0)
# A request that ran into its time limit may do so again: one more try, not all of them.
_SLOW_TRIES = 2
_TRIES_FOR_ONE_RECORD = 2
# Requests in a row that failed with every try, after which a sync asks no more.
_SILENT_AFTER = 3


@dataclass(frozen=True)
class SignIn:
    """A stored sign-in. The ids, 15 characters each, are None for a token stored before its identity URL was kept."""

    token: Optional[str] = field(default=None, repr=False)
    org_id: Optional[str] = None
    user_id: Optional[str] = None

    @classmethod
    def stored_in(cls, config: object) -> SignIn:
        credentials = (config.get("credentials") if isinstance(config, dict) else None) or {}
        token, identity = credentials.get("access_token"), credentials.get("id")
        # The identity URL Salesforce sends with each token ends in /<org id>/<user id>.
        ids = identity.rstrip("/").split("/")[-2:] if isinstance(identity, str) else []
        known = len(ids) == 2 and ids[0].startswith("00D")
        return cls(
            token if isinstance(token, str) and token else None,
            ids[0][:15] if known else None, ids[1][:15] if known else None,
        )


class _Sync:
    """What the requests of one sync know of each other."""

    def __init__(self) -> None:
        self.account: Optional[tuple[str, str]] = None
        self.failed = 0
        self.over: Optional[HTTPResponse | RequestUnanswered] = None

    def reads_as(self, sign_in: SignIn) -> None:
        """One sync reads Salesforce as one account: what another one does not see would read as deleted."""
        if sign_in.org_id is None or sign_in.user_id is None:
            return
        account = (sign_in.org_id, sign_in.user_id)
        if self.account is None:
            self.account = account
        elif account != self.account:
            raise RequestUnanswered(
                ACCOUNT_CHANGED, "Somebody signed in to Salesforce with another account while the sync ran.",
            )

    def note(self, outcome: HTTPResponse | RequestUnanswered) -> None:
        """How a request ended, after its last try."""
        if isinstance(outcome, RequestUnanswered):
            served, final = False, outcome.code == ACCOUNT_CHANGED
        else:
            refusal = _refusal(outcome)
            served = refusal is None or not _unserved(refusal)
            final = refusal is not None and (refusal.day_spent or refusal.status == _UNAUTHORIZED)
        self.failed = 0 if served else self.failed + 1
        if final or self.failed >= _SILENT_AFTER:
            self.over = outcome


_sync: ContextVar[Optional[_Sync]] = ContextVar("salesforce_sync", default=None)


@contextmanager
def patient(session: Optional[SalesforceSession]) -> Generator[None, None, None]:
    """The requests sent in this block, also by the tasks started in it, are those of one sync."""
    if session is not None:
        session.try_refused_again()
    token = _sync.set(_Sync())
    try:
        yield
    finally:
        _sync.reset(token)


def asks_no_more() -> bool:
    """Whether the running sync sends nothing more: each request gets the answer that ended it."""
    sync = _sync.get()
    return sync is not None and sync.over is not None


def ask_no_more(reason: RequestUnanswered) -> None:
    """From here on nothing of the running sync is sent: each request gets ``reason`` instead."""
    sync = _sync.get()
    if sync is not None:
        sync.over = reason


def _refusal(answer: HTTPResponse) -> Optional[SalesforceRequestFailed]:
    return SalesforceRequestFailed(answer.status, answer.text()) if answer.status >= 400 else None


def _unserved(refusal: SalesforceRequestFailed) -> bool:
    """Salesforce could not serve requests just then. Its limit per hour or day is no such answer: that one stays."""
    return refusal.too_many_at_once or (
        is_retryable_status(refusal.status) and refusal.error_code != LIMIT_EXCEEDED
    )


def _only_reads(request: HTTPRequest) -> bool:
    """A GET, or a composite request made of nothing else."""
    if request.method.upper() == "GET":
        return True
    parts = request.body.get("compositeRequest") if isinstance(request.body, dict) else None
    return bool(parts) and all(isinstance(part, dict) and part.get("method") == "GET" for part in parts)


class SalesforceSession:
    """Takes the place of the REST client in the connector's ``SalesforceDataSource``."""

    def __init__(self, client: SalesforceRESTClient, connector: BaseConnector, sign_in: SignIn) -> None:
        self._client = client
        self._connector = connector
        self._sign_in = sign_in
        self._lock = asyncio.Lock()
        # A token Salesforce answered 401 to, and that answer: it is not sent again.
        self._ended: Optional[tuple[str, HTTPResponse]] = None
        # A token that can neither be renewed nor is replaced: signing in again is all that helps.
        self._refused: Optional[str] = None
        self._renewals = 0
        self._not_renewed: Optional[RequestUnanswered] = None

    @property
    def headers(self) -> dict[str, str]:
        return self._client.headers

    @property
    def sign_in(self) -> SignIn:
        return self._sign_in

    async def execute(self, request: HTTPRequest, **kwargs: Any) -> HTTPResponse:  # noqa: ANN401
        sync = _sync.get()
        if sync is None:
            return await self._ask(request, kwargs, _TRIES_FOR_ONE_RECORD)
        if isinstance(sync.over, RequestUnanswered):
            raise RequestUnanswered(sync.over.code, sync.over.message)
        if sync.over is not None:
            return sync.over
        kwargs.setdefault("timeout", _SYNC_TIMEOUT)
        try:
            answer = await self._ask(request, kwargs, 1 if sync.failed else None)
        except RequestUnanswered as e:
            sync.note(e)
            raise
        sync.note(answer)
        return answer

    async def _ask(self, request: HTTPRequest, kwargs: dict[str, Any], tries: Optional[int]) -> HTTPResponse:
        """Salesforce's answer, asked for up to ``tries`` times (None: as often as the policy says). The answer to the
        last try is returned as it is; no answer at all raises ``RequestUnanswered``."""
        if not _only_reads(request):
            return await self._send(request, kwargs)
        policy = self._connector.resilience
        allowed = 1 if policy is None else policy.max_retries + 1
        tries = allowed if tries is None else min(tries, allowed)
        tried = slow = 0

        async def once() -> HTTPResponse:
            nonlocal tried, slow
            tried += 1
            last = tried >= tries
            try:
                answer = await self._signed_in(request, kwargs)
            except RequestUnanswered as e:
                if last or e.code != SIGN_IN_NOT_RENEWED:
                    raise
                raise _again(request, HttpStatusCode.SERVICE_UNAVAILABLE.value) from e
            except RETRYABLE_NETWORK_ERRORS as e:
                timed_out = isinstance(e, httpx.ReadTimeout)
                slow += timed_out
                if not last and slow < _SLOW_TRIES:
                    raise
                raise RequestUnanswered(
                    TIMED_OUT if timed_out else NO_ANSWER,
                    "Salesforce did not answer in time, also when PipesHub asked again." if timed_out
                    else "PipesHub could not reach Salesforce, also when it tried again.",
                ) from e
            refusal = _refusal(answer)
            if refusal is None or last:
                return answer
            if refusal.error_code == QUERY_TIMEOUT:
                slow += 1
                if slow < _SLOW_TRIES:
                    raise _again(request, HttpStatusCode.GATEWAY_TIMEOUT.value)
            elif refusal.too_many_at_once:
                raise _again(request, HttpStatusCode.TOO_MANY_REQUESTS.value)
            elif _unserved(refusal):
                raise _again(request, refusal.status, answer.headers.get("retry-after"))
            elif refusal.status == _UNAUTHORIZED and self._refused != self._sign_in.token:
                raise _again(request, HttpStatusCode.SERVICE_UNAVAILABLE.value)  # renewed once more while it was sent
            return answer

        return await (once() if policy is None else policy.run(once))

    async def _signed_in(self, request: HTTPRequest, kwargs: dict[str, Any]) -> HTTPResponse:
        """The answer to the sign-in in use, or to the one that takes its place when Salesforce refuses it."""
        sent = self._sign_in.token or ""
        if self._ended is None or self._ended[0] != sent:
            answer = await self._send(request, kwargs)
            if answer.status != _UNAUTHORIZED:
                return answer
            self._ended = (sent, answer)
        refused = self._ended[1]
        if not await self._replace(sent):
            return refused
        sent = self._sign_in.token or ""
        answer = await self._send(request, kwargs)
        if answer.status == _UNAUTHORIZED:
            self._ended = (sent, answer)
            if (await self._stored()).token == sent:
                # Salesforce refuses a fresh session too: renewing it once more would not help.
                self._refused = sent
        return answer

    async def _send(self, request: HTTPRequest, kwargs: dict[str, Any]) -> HTTPResponse:
        sync = _sync.get()
        if sync is not None:
            sync.reads_as(self._sign_in)
        request.headers = {**request.headers, "Authorization": f"Bearer {self._sign_in.token}"}
        return await self._client.execute(request, **kwargs)

    async def use_stored(self) -> None:
        """Take the sign-in that is stored now: a session renewed elsewhere, or the account somebody signed in with."""
        stored = await self._stored()
        if stored.token and stored.token != self._sign_in.token:
            self._take(stored)

    def try_refused_again(self) -> None:
        """What made Salesforce refuse the sign-in may have been put right there."""
        self._refused = self._ended = None

    async def instead_of(self, token: str) -> Optional[str]:
        """The token to use after Salesforce refused ``token`` for a download; None when signing in again is all that
        helps. Raises ``RequestUnanswered`` when it cannot be renewed just now."""
        return self._sign_in.token if await self._replace(token) else None

    async def _replace(self, refused: str) -> bool:
        """Put another sign-in than the ``refused`` one in use: the stored one, when it is another by now, else a renewed
        one. False when there is none to be had."""
        renewals = self._renewals
        async with self._lock:
            try:
                stored = await self._stored()
                if stored.token and stored.token != refused:
                    self._take(stored)
                    return True
                if self._refused == refused:
                    return False
                if self._renewals != renewals and self._not_renewed is not None:
                    raise self._not_renewed  # tried while this request waited for the lock
                self._renewals += 1
                self._not_renewed = None
                why_not = await renew_access_token(self._connector, refused)
                if why_not is not None:
                    self._refused = refused
                    return False
                self._take(await self._stored())
                return True
            except RequestUnanswered:
                raise
            except Exception as e:
                log_refresh_failure(self._connector.logger, EVENT_CHECK_FAILED, e.__cause__ or e)
                self._not_renewed = RequestUnanswered(
                    SIGN_IN_NOT_RENEWED,
                    "Salesforce ended the connector's session and PipesHub could not renew it just now.",
                )
                raise self._not_renewed from e

    async def _stored(self) -> SignIn:
        """Raises when the settings cannot be read: our own outage must not read as "signed out"."""
        return SignIn.stored_in(await self._connector.config_service.get_config(
            f"/services/connectors/{self._connector.connector_id}/config", use_cache=False, raise_on_error=True,
        ))

    def _take(self, stored: SignIn) -> None:
        self._sign_in = stored
        self._client.headers["Authorization"] = f"Bearer {stored.token}"


def _again(request: HTTPRequest, status: int, retry_after: Optional[str] = None) -> httpx.HTTPStatusError:
    """Makes ``ResiliencePolicy.run`` wait and ask again: it goes by a status, and Salesforce says some of this only in
    the body."""
    return httpx.HTTPStatusError(
        "ask again", request=httpx.Request(request.method, request.url),
        response=httpx.Response(status, headers={"Retry-After": retry_after} if retry_after else None),
    )
