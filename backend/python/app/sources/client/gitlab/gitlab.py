import contextlib
import ipaddress
import logging
import math
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import gitlab
import requests
import urllib3
from gitlab import Gitlab
from pydantic import BaseModel, Field  # type: ignore

from app.config.configuration_service import ConfigurationService
from app.services.base_client import parse_retry_after
from app.sources.client.http.address_guard import AddressGuardAdapter
from app.sources.client.iclient import IClient
from app.utils.oauth_config import oauth_app_public_only, resolve_instance_url
from app.utils.request_deadline import seconds_left

# Hard ceiling (seconds) on a single ``Retry-After`` wait inside python-gitlab.
# python-gitlab's per-request rate-limit handling calls ``time.sleep(Retry-After)``
# whenever it sees a 429 with the header set and ``obey_rate_limit=True``
# (the default). On a misbehaving self-managed EE deployment that header can
# come back at several minutes per request; combined with ``max_retries=10``
# and the absence of progress logging in a ``get_all=True`` sweep, that turns
# any large sync into a multi-hour "looks hung" symptom. Capping the header
# here keeps the SDK behaviour unchanged for sensible servers and bounds the
# pathological case to a value the operator can actually observe.
_DEFAULT_MAX_RETRY_AFTER_SECONDS = 60
_GITLAB_MAX_RETRY_AFTER_ENV = "GITLAB_MAX_RETRY_AFTER_SECONDS"

# GitLab REST default is 20 items/page; the maximum is 100. Setting this on
# the Gitlab() constructor makes every .list() call inherit it, so callers
# that omit per_page (issues, MRs, notes, members, repo trees) get 100
# instead of 20 — roughly 5× fewer HTTP round-trips across a full sync.
_GITLAB_PER_PAGE = 100

# Retries of a call made under a deadline (``deadline_after``): 6.3 s of waits, not the 102 s of python-gitlab's ten.
_RETRIES_UNDER_DEADLINE = 6


def _resolve_max_retry_after_seconds(logger: logging.Logger | None = None) -> int:
    raw = os.environ.get(_GITLAB_MAX_RETRY_AFTER_ENV)
    if not raw:
        return _DEFAULT_MAX_RETRY_AFTER_SECONDS
    try:
        v = int(raw)
        if v <= 0:
            raise ValueError("must be > 0")
        return v
    except ValueError:
        if logger is not None:
            logger.warning(
                "Ignoring invalid %s=%r; using default %ss",
                _GITLAB_MAX_RETRY_AFTER_ENV,
                raw,
                _DEFAULT_MAX_RETRY_AFTER_SECONDS,
            )
        return _DEFAULT_MAX_RETRY_AFTER_SECONDS


class GitLabResponse(BaseModel):
    success: bool
    data: Any | None = None
    error: str | None = None
    message: str | None = None
    # Preserved separately from `error`: stringifying the SDK exception loses
    # the status, and callers need 401 (re-auth) apart from 403, 404 and 5xx.
    status_code: int | None = None
    # Seconds GitLab asked the caller to wait (``Retry-After`` on a 429), when it said.
    retry_after: float | None = None
    # ``RateLimit-Remaining`` and the seconds until ``RateLimit-Reset`` of the answer, when GitLab sent them.
    rate_limit_remaining: int | None = None
    rate_limit_reset_in: float | None = None
    # The failure behind ``error`` when GitLab gave no answer at all: only its type tells an outage from a refusal.
    cause: Any | None = Field(default=None, exclude=True, repr=False)

    def to_dict(self) -> dict[str, Any]:  # type: ignore
        return self.model_dump()


@dataclass(frozen=True)
class RateLimitSignal:
    """What one GitLab answer said about its rate limit.

    ``wait`` is set only when the answer refused the call for the limit: a 429, or a 403 that carries
    ``Retry-After`` or ``RateLimit-Remaining: 0``. It is ``Retry-After``, else the time until ``RateLimit-Reset``,
    else ``_UNKNOWN_RATE_LIMIT_WAIT_SECONDS``: a refusal that does not say when it lifts is still a rate limit, and
    a caller reads ``wait`` to tell one from a plain 403.
    """

    wait: float | None
    remaining: int | None
    reset_in: float | None


_UNKNOWN_RATE_LIMIT_WAIT_SECONDS = 60.0


def read_rate_limit_headers(status: int | None, headers: Mapping[str, str], now: float | None = None) -> RateLimitSignal:
    """Read GitLab's rate-limit headers (docs.gitlab.com/administration/settings/user_and_ip_rate_limits/)."""
    now = time.time() if now is None else now
    raw_remaining = headers.get("RateLimit-Remaining")
    remaining = int(raw_remaining) if raw_remaining and raw_remaining.strip().isdigit() else None
    reset_in: float | None = None
    raw_reset = headers.get("RateLimit-Reset")
    if raw_reset:
        try:
            reset_in = max(0.0, float(raw_reset) - now)
        except ValueError:
            reset_in = None
        # "inf" and "nan" parse as floats; neither is a time anyone can wait for.
        if reset_in is not None and not math.isfinite(reset_in):
            reset_in = None
    retry_after = parse_retry_after(headers.get("Retry-After"))
    if retry_after is not None and not math.isfinite(retry_after):
        retry_after = None
    limited = status == 429 or (status == 403 and (retry_after is not None or remaining == 0))
    wait: float | None = None
    if limited:
        wait = next((w for w in (retry_after, reset_in) if w is not None), _UNKNOWN_RATE_LIMIT_WAIT_SECONDS)
    return RateLimitSignal(wait=wait, remaining=remaining, reset_in=reset_in)


# The last rate-limit signal a REST answer carried, per worker thread. python-gitlab raises on a 429 without its
# headers, so the session records them here and the connector's runtime reads them in the same thread after the call.
_REST_SIGNAL = threading.local()


def clear_rate_limit_signal() -> None:
    _REST_SIGNAL.value = None


def take_rate_limit_signal() -> RateLimitSignal | None:
    """The signal of the last REST answer this thread received since the last clear, and clear it."""
    signal = getattr(_REST_SIGNAL, "value", None)
    _REST_SIGNAL.value = None
    return signal


def _is_loopback_host(host: str) -> bool:
    """True for a host that cannot be observed from the network."""
    # Only the one name every resolver pins to loopback; others could be remapped.
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# Server-wide opt-in for self-managed GitLab reached over plain http on a
# network the operator trusts. Off by default.
ALLOW_INSECURE_HTTP_ENV = "PIPESHUB_GITLAB_ALLOW_INSECURE_HTTP"


def _insecure_http_allowed() -> bool:
    return os.getenv(ALLOW_INSECURE_HTTP_ENV, "").strip().lower() in {"1", "true", "yes"}


def _require_secure_url(url: str, logger: logging.Logger | None = None) -> None:
    """Refuse to hand an access token to a plaintext instance.

    python-gitlab sends the token (personal access token or OAuth) as a header on
    every request, so an ``http://`` instance URL exposes it to anything on the
    path. Loopback, where there is no network to observe, is allowed without TLS;
    any other plain-http host only when the operator has opted in.
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        return
    if parsed.scheme == "http" and _is_loopback_host(host):
        return
    if parsed.scheme == "http" and _insecure_http_allowed():
        (logger or logging.getLogger(__name__)).warning(
            "Sending the GitLab access token over plain http because %s is set",
            ALLOW_INSECURE_HTTP_ENV,
        )
        return
    raise ValueError(
        f"Refusing to send the GitLab access token to host {host!r} over "
        f"{parsed.scheme or 'an unknown scheme'}: the instance URL must use https. "
        "http is allowed only for a loopback host, or on a trusted private network "
        f"when the server sets {ALLOW_INSECURE_HTTP_ENV}=true."
    )


class GitLabReadTimeout(requests.exceptions.RequestException):
    """A GitLab server that accepted the request and then stopped answering.

    python-gitlab 8 retries ``requests.exceptions.Timeout`` when
    ``retry_transient_errors`` is on (up to 10 attempts with backoff), so one
    stalled call would hold a worker thread for ten per-request timeouts, and
    ``asyncio.wait_for`` cannot interrupt that thread. python-gitlab 6 raised
    the first read timeout. This type is deliberately not a ``Timeout`` or a
    ``ConnectionError``, so python-gitlab raises it at once; callers that
    want another attempt retry at their own level.
    """


class _TokenSafeSession(requests.Session):
    """Keeps the GitLab token on its own server across redirects.

    requests strips ``Authorization`` when a redirect leaves the host (or drops
    from https to http), but keeps custom headers, so python-gitlab's
    ``PRIVATE-TOKEN`` would follow a redirect anywhere. It is stripped under the
    same rule.
    """

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:  # noqa: ANN401 - requests.Session.send's keyword arguments
        try:
            return super().send(request, **kwargs)
        except requests.exceptions.ReadTimeout as exc:
            # A connect timeout is a ConnectionError and keeps python-gitlab's retry.
            raise GitLabReadTimeout(str(exc), request=request) from exc
        except requests.exceptions.ConnectionError as exc:
            # A stall while reading the body comes out of requests as a ConnectionError.
            if exc.args and isinstance(exc.args[0], urllib3.exceptions.ReadTimeoutError):
                raise GitLabReadTimeout(str(exc), request=request) from exc
            raise

    def rebuild_auth(self, prepared_request: requests.PreparedRequest, response: requests.Response) -> None:
        if self.should_strip_auth(response.request.url, prepared_request.url):
            prepared_request.headers.pop("PRIVATE-TOKEN", None)
        super().rebuild_auth(prepared_request, response)


def _secure_session(logger: logging.Logger | None = None, *, allow_private: bool | None = None) -> requests.Session:
    """A session that never carries the GitLab token off its server or onto plain http,
    and never reaches an address the deployment forbids (see ``AddressGuardAdapter``).

    python-gitlab follows redirects on GET and HEAD. Each redirect target must
    pass the same rule as the instance URL before it is requested, and a
    redirect to another server loses the token (see ``_TokenSafeSession``).
    """

    def refuse_insecure_redirect(response: requests.Response, *args: object, **kwargs: object) -> requests.Response:
        if response.is_redirect:
            _require_secure_url(urljoin(response.url, response.headers.get("location", "")), logger)
        return response

    session = _TokenSafeSession()
    session.hooks["response"].append(refuse_insecure_redirect)
    guard = AddressGuardAdapter(allow_private=allow_private)
    session.mount("http://", guard)
    session.mount("https://", guard)
    return session


class GitLabClientViaToken:
    def __init__(
        self,
        token: str,
        url: str | None = None,
        timeout: float | None = None,
        api_version: str | None = "4",
        retry_transient_errors: bool | None = None,
        max_retries: int | None = None,
        obey_rate_limit: bool | None = None,
        auth_type: str = "OAUTH",
        max_retry_after_seconds: int | None = None,
        logger: logging.Logger | None = None,
        *,
        allow_private: bool | None = None,
    ) -> None:
        self.token = token
        # False holds every call to public addresses (a person's own GitLab instance URL);
        # None keeps the deployment's rule.
        self.allow_private = allow_private
        self.url = url or "https://gitlab.com"
        self.timeout = timeout
        self.api_version = api_version
        self.retry_transient_errors = retry_transient_errors
        self.max_retries = max_retries
        self.obey_rate_limit = obey_rate_limit
        self.auth_type = auth_type  # "OAUTH" or "API_TOKEN"
        self._logger = logger or logging.getLogger(__name__)
        self.max_retry_after_seconds = (
            max_retry_after_seconds
            if max_retry_after_seconds is not None
            else _resolve_max_retry_after_seconds(self._logger)
        )

        self._sdk: Gitlab | None = None

    def create_client(self) -> Gitlab:
        _require_secure_url(self.url, self._logger)
        kwargs: dict[str, Any] = {"url": self.url}

        # Use private_token for PAT-based auth, oauth_token for OAuth flows
        if self.auth_type == "API_TOKEN":
            kwargs["private_token"] = self.token
        else:
            kwargs["oauth_token"] = self.token

        if self.timeout is not None:
            kwargs["timeout"] = self.timeout
        if self.api_version is not None:
            kwargs["api_version"] = self.api_version
        if self.retry_transient_errors is not None:
            kwargs["retry_transient_errors"] = self.retry_transient_errors
        # NOTE: ``max_retries`` and ``obey_rate_limit`` are deliberately NOT
        # forwarded to ``gitlab.Gitlab(**kwargs)``. They are per-request
        # kwargs on ``Gitlab.http_request()`` in python-gitlab, not
        # constructor kwargs. Older python-gitlab forwards unknown kwargs
        # to its HTTP backend (e.g. ``RequestsBackend.__init__``) which
        # raises ``TypeError: unexpected keyword argument 'max_retries'``.
        # We keep the fields on this wrapper for API stability with the
        # existing config surface but ignore them at construction time.

        kwargs["per_page"] = _GITLAB_PER_PAGE
        kwargs["session"] = _secure_session(self._logger, allow_private=self.allow_private)
        self._sdk = gitlab.Gitlab(**kwargs)
        self._install_retry_after_cap(self._sdk)
        if self.obey_rate_limit is False:
            self._answer_rate_limits_at_once(self._sdk)
        return self._sdk

    @staticmethod
    def _answer_rate_limits_at_once(sdk: Gitlab) -> None:
        """Make python-gitlab raise a 429 instead of sleeping it out in the calling thread.

        python-gitlab sleeps ``Retry-After`` (or until ``RateLimit-Reset``, uncapped) up to ten times per request
        inside the worker thread. A caller that runs it under a wall-clock budget then times out while the thread
        keeps sleeping and holds a pool worker; the caller waits the limit out itself instead.
        """
        request = sdk.http_request

        def http_request(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - python-gitlab's own signature
            kwargs.setdefault("obey_rate_limit", False)
            if seconds_left() is not None:
                kwargs.setdefault("max_retries", _RETRIES_UNDER_DEADLINE)
            return request(*args, **kwargs)

        sdk.http_request = http_request  # type: ignore[method-assign]

    def _install_retry_after_cap(self, sdk: Gitlab) -> None:
        """Bound the ``Retry-After`` header python-gitlab will sleep on.

        python-gitlab 6.x rate-limit logic reads ``response.headers["Retry-After"]``
        as the wait time before retrying a 429, with no upper bound. We wrap the
        underlying ``requests.Session.send`` so that any 429 with
        ``Retry-After > max_retry_after_seconds`` is rewritten to the cap before
        the SDK sees it. This keeps python-gitlab's existing retry/backoff
        contract intact (still honours rate-limit signalling, still bounded by
        ``max_retries``) while preventing single-call hangs of multiple minutes
        on a misbehaving self-managed EE deployment.
        """
        cap = self.max_retry_after_seconds
        # Only python-gitlab's own sleep needs the cap; a caller that waits itself gets what GitLab asked for.
        capping = self.obey_rate_limit is not False
        logger = self._logger
        session = getattr(sdk, "session", None)
        if session is None or not hasattr(session, "send"):
            return
        # Idempotency marker lives on the session, with an ``is True``
        # check so a ``MagicMock`` test session (whose auto-created
        # attributes are truthy MagicMock instances, not ``True``) does
        # not falsely report "already wrapped" and skip installation.
        if getattr(session, "_pipeshub_retry_after_capped", False) is True:
            return
        orig_send = session.send

        def capped_send(request: Any, **kwargs: Any) -> Any:
            left = seconds_left()
            if left is not None:
                if left <= 0:
                    raise requests.exceptions.ReadTimeout("no time left for this GitLab call", request=request)
                own = kwargs.get("timeout")
                kwargs["timeout"] = min(own, left) if isinstance(own, (int, float)) else left
            response = orig_send(request, **kwargs)
            # Before the cap below rewrites Retry-After: the caller that waits wants what GitLab asked for.
            with contextlib.suppress(Exception):
                _REST_SIGNAL.value = read_rate_limit_headers(response.status_code, response.headers)
            try:
                if not capping or response.status_code != 429:
                    return response
                raw = response.headers.get("Retry-After")
                if raw is None:
                    return response
                try:
                    seconds = int(raw)
                except (TypeError, ValueError):
                    return response
                if seconds > cap:
                    logger.warning(
                        "GitLab returned Retry-After=%ss on %s %s; capping to %ss "
                        "to avoid a long synchronous sleep inside python-gitlab.",
                        seconds,
                        getattr(request, "method", "?"),
                        getattr(request, "url", "?"),
                        cap,
                    )
                    response.headers["Retry-After"] = str(cap)
            except Exception:
                # Never let an introspection bug break a real request.
                pass
            return response

        session.send = capped_send  # type: ignore[assignment]
        try:
            session._pipeshub_retry_after_capped = True  # type: ignore[attr-defined]
        except Exception:
            # Some session-like objects may forbid arbitrary attributes;
            # in that case we just accept that re-installation re-wraps.
            pass

    def get_sdk(self) -> Gitlab:
        if self._sdk is None:
            # lazy init if not yet created
            return self.create_client()
        return self._sdk

    def get_base_url(self) -> str:
        return self.url

    def get_token(self) -> str:
        return self.token

    def set_token(self, token: str) -> None:
        """Update the active token in-place so long-lived instances pick up refreshed credentials.

        Mutates both the local ``token`` field and the underlying SDK instance's
        token attribute so API calls issued after this call use the new token
        without requiring a full client rebuild.
        """
        self.token = token
        if self._sdk is not None:
            if self.auth_type == "API_TOKEN":
                self._sdk.private_token = token
                # python-gitlab stores private token in http session headers
                self._sdk._set_auth_info()
            else:
                self._sdk.oauth_token = token
                self._sdk._set_auth_info()


class GitLabConfig(BaseModel):
    token: str = Field(..., description="GitLab private token")
    url: str | None = Field(
        default="https://gitlab.com", description="GitLab instance URL"
    )
    timeout: float | None = None
    api_version: str | None = Field(default="4", description="GitLab API version")
    retry_transient_errors: bool | None = None
    max_retries: int | None = None
    obey_rate_limit: bool | None = None

    def create_client(self) -> GitLabClientViaToken:
        return GitLabClientViaToken(
            token=self.token,
            url=self.url,
            timeout=self.timeout,
            api_version=self.api_version,
            retry_transient_errors=self.retry_transient_errors,
            max_retries=self.max_retries,
            obey_rate_limit=self.obey_rate_limit,
        )


class GitLabClient(IClient):
    def __init__(self, client: GitLabClientViaToken) -> None:
        self.client = client

    def get_client(self) -> GitLabClientViaToken:
        return self.client

    @property
    def allow_private(self) -> bool | None:
        return self.client.allow_private

    def get_sdk(self) -> Gitlab:
        return self.client.get_sdk()

    def get_token(self) -> str:
        return self.client.get_token()

    @classmethod
    def build_with_config(
        cls,
        config: GitLabConfig,
    ) -> "GitLabClient":
        client = config.create_client()
        client.get_sdk()
        return cls(client)

    @classmethod
    async def build_from_services(
        cls,
        logger: logging.Logger,
        config_service: ConfigurationService,
        connector_instance_id: str | None = None,
        *,
        obey_rate_limit: bool | None = None,
    ) -> "GitLabClient":
        """Build GitLabClient using configuration service
        Args:
            logger: Logger instance
            config_service: Configuration service instance
            obey_rate_limit: False makes a REST call answer a 429 at once instead of python-gitlab sleeping it out
        Returns:
            GitLabClient instance
        """
        config = await cls._get_connector_config(
            logger, config_service, connector_instance_id
        )
        if not config:
            raise ValueError("Failed to get GitLab connector configuration")
        auth_config = config.get("auth", {})
        if not auth_config:
            raise ValueError("Auth configuration missing for GitLab connector")
        # Credentials are written by the OAuth flow. A token-only (API_TOKEN)
        # connector has none, so they are required only for OAUTH below.
        credentials_config = config.get("credentials") or {}
        auth_type = auth_config.get(
            "authType", "OAUTH"
        )  # "OAUTH" or "API_TOKEN"; default is OAUTH

        # instanceUrl supports self-managed GitLab EE; falls back to gitlab.com.
        # Resolve via shared OAuth-app config when the per-instance value is
        # missing so legacy installs (where instanceUrl was stripped from the
        # connector-instance auth) keep working.
        instance_url = await resolve_instance_url(
            auth_config,
            config_service,
            default="https://gitlab.com",
            logger=logger,
        )
        timeout = auth_config.get("timeout", 60)
        # A person's own connector reaches public addresses only, unless an org app vouches for the host.
        allow_private = False if await oauth_app_public_only(auth_config, config_service, logger) else None

        # Let python-gitlab retry transient 5xx (500/502/503/504/52x) with
        # exponential backoff. Without this, every transient GitLab blip
        # surfaces as a hard ``success=False`` to callers, which in sync
        # paths means silent data loss for that run.
        #
        # NOTE: only ``retry_transient_errors`` is accepted by python-gitlab's
        # ``Gitlab()`` constructor. ``max_retries`` and ``obey_rate_limit``
        # are per-request kwargs on ``http_request()`` and must NOT be passed
        # here — older versions forward unknown kwargs to the HTTP backend
        # which rejects them with TypeError. ``obey_rate_limit=False`` is
        # applied per request by ``GitLabClientViaToken`` instead.
        if auth_type == "API_TOKEN":
            token = auth_config.get("token", "")
            if not token:
                raise ValueError("Token required for API_TOKEN auth type")
            client = GitLabClientViaToken(
                token,
                instance_url,
                timeout,
                retry_transient_errors=True,
                auth_type="API_TOKEN",
                logger=logger,
                allow_private=allow_private,
                obey_rate_limit=obey_rate_limit,
            )
            client.create_client()
        elif auth_type == "OAUTH":
            if not credentials_config:
                raise ValueError(
                    "Credentials configuration not found in Gitlab connector configuration"
                )
            access_token = credentials_config.get("access_token", "")
            if not access_token:
                raise ValueError("Access token required for OAuth auth type")
            client = GitLabClientViaToken(
                access_token,
                instance_url,
                timeout,
                retry_transient_errors=True,
                auth_type="OAUTH",
                logger=logger,
                allow_private=allow_private,
                obey_rate_limit=obey_rate_limit,
            )
            client.create_client()
        else:
            raise ValueError(f"Invalid auth type: {auth_type}")
        return cls(client)

    @staticmethod
    async def _get_connector_config(
        logger: logging.Logger,
        config_service: ConfigurationService,
        connector_instance_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch connector config from etcd for GitLab."""
        try:
            config = await config_service.get_config(
                f"/services/connectors/{connector_instance_id}/config"
            )
            if not config:
                raise ValueError(
                    f"Failed to get GitLab connector configuration for instance {connector_instance_id}"
                )
            return config
        except Exception as e:
            raise ValueError(
                f"Failed to get GitLab connector configuration for instance {connector_instance_id}"
            ) from e
