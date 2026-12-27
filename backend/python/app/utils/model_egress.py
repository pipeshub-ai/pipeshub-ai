"""Connections to the AI model servers an admin configures.

An endpoint's text is checked when a model is built and its name is looked up when a config
is saved, but the HTTP client resolves the name again for every new connection, and the DNS
answer can change in between. The network backends here make that one lookup the check: they
resolve the name, refuse it if any answer is an address the deployment must not reach, and
dial the checked address. TLS still uses the URL's host for SNI and certificate checks.

Link-local and cloud metadata addresses are always refused. Private addresses are refused
only with ``PIPESHUB_BLOCK_PRIVATE_ADDRESSES`` on, and never for the deployment's own Ollama
(``OLLAMA_API_URL``).

A request that goes through an ``HTTP(S)_PROXY`` is not pinned: the proxy resolves the name itself,
so it must filter destinations. With a ``PIPESHUB_*`` proxy set, such a request is also checked here by
the same rule before it is sent, and an endpoint on a bare service name, a private address or a name for
this server is dialled directly.
"""

from __future__ import annotations

import contextlib
import functools
import ipaddress
import os
import re
import socket
import threading
import time
from collections.abc import Iterable
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpcore
import httpx

# Private httpx API, pinned by tests/unit/utils/test_model_egress.py.
from httpx._utils import URLPattern, get_environment_proxies

from app.utils.logger import create_logger
from app.utils.outbound_proxy import is_internal_name, managed
from app.utils.url_fetcher import (
    PRIVATE_ADDRESS_SWITCH_ENV,
    IPAddress,
    _ip_is_blocked,
    announce_refused,
    is_never_allowed_address,
    literal_ip,
    private_addresses_blocked,
)
from app.utils.url_redaction import redact_url

logger = create_logger(__name__)

_URL_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")

SocketOptions = Iterable[tuple[int, int, int] | tuple[int, int, int | bytes] | tuple[int, int, None, int]]


class EndpointRefused(httpcore.ConnectError):
    """The model endpoint's host is, or resolves to, an address this deployment refuses."""


def is_platform_endpoint(endpoint: str | None) -> bool:
    """Whether *endpoint* is the Ollama address the deployment itself supplies."""
    platform = (os.getenv("OLLAMA_API_URL") or "").rstrip("/")
    return bool(platform) and endpoint is not None and endpoint.rstrip("/") == platform


def private_allowed_for(endpoint: str | None) -> bool:
    return not private_addresses_blocked() or is_platform_endpoint(endpoint)


def address_refusal(addresses: Iterable[IPAddress], *, allow_private: bool) -> str | None:
    """Why a host with these addresses may not be called, or None. Every address must pass: one
    bad answer among good ones is enough, since the client may dial any of them."""
    addresses = list(addresses)
    refused = next((ip for ip in addresses if is_never_allowed_address(ip)), None)
    if refused is not None:
        announce_refused(refused)
        return "a link-local, unspecified or cloud metadata address, which is never allowed"
    refused = None if allow_private else next((ip for ip in addresses if _ip_is_blocked(ip)), None)
    if refused is not None:
        announce_refused(refused)
        return f"a private or internal address, which this deployment does not allow ({PRIVATE_ADDRESS_SWITCH_ENV})"
    return None


def parse_answers(infos: Iterable[tuple[Any, ...]]) -> list[IPAddress]:
    addresses: list[IPAddress] = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip not in addresses:
            addresses.append(ip)
    return addresses


def _vetted(host: str, addresses: list[IPAddress], *, allow_private: bool) -> list[IPAddress]:
    if not addresses:
        raise httpcore.ConnectError(f"Model endpoint {host!r} does not resolve to any address")
    reason = address_refusal(addresses, allow_private=allow_private)
    if reason is not None:
        # The SDKs reword connect errors, so this log line is where an admin sees the reason.
        # It leaves out the resolved addresses, which describe the deployment's network.
        logger.warning("Refused to connect to model endpoint %r: it resolves to %s", host, reason)
        raise EndpointRefused(f"Model endpoint {host!r} resolves to {reason}.")
    return addresses


def _lookup_error(host: str, error: socket.gaierror) -> httpcore.ConnectError:
    if error.errno == socket.EAI_AGAIN:
        return httpcore.ConnectError(f"Temporary DNS failure looking up model endpoint {host!r}")
    return httpcore.ConnectError(f"Model endpoint {host!r} does not resolve")


class VettedAsyncBackend(httpcore.AsyncNetworkBackend):
    """Resolves once per new connection, refuses a refused address, dials the checked one."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend, *, allow_private: bool) -> None:
        self._inner = inner
        self._allow_private = allow_private

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: SocketOptions | None = None,
    ) -> httpcore.AsyncNetworkStream:
        literal = literal_ip(host)
        if literal is not None:
            addresses = [literal]
        else:
            try:
                with anyio.fail_after(timeout):
                    infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except TimeoutError as e:
                raise httpcore.ConnectTimeout(f"Timed out looking up model endpoint {host!r}") from e
            except socket.gaierror as e:
                raise _lookup_error(host, e) from e
            addresses = parse_answers(infos)
        *fallbacks, last = _vetted(host, _require_this_server(host, addresses), allow_private=self._allow_private)
        options = {"timeout": timeout, "local_address": local_address, "socket_options": socket_options}
        for ip in fallbacks:
            with contextlib.suppress(httpcore.ConnectError, httpcore.ConnectTimeout):
                return await self._inner.connect_tcp(str(ip), port, **options)
        return await self._inner.connect_tcp(str(last), port, **options)

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: SocketOptions | None = None
    ) -> httpcore.AsyncNetworkStream:
        raise EndpointRefused("A model endpoint cannot be a unix socket.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class VettedSyncBackend(httpcore.NetworkBackend):
    """The blocking twin of ``VettedAsyncBackend``."""

    def __init__(self, inner: httpcore.NetworkBackend, *, allow_private: bool) -> None:
        self._inner = inner
        self._allow_private = allow_private

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: SocketOptions | None = None,
    ) -> httpcore.NetworkStream:
        literal = literal_ip(host)
        if literal is not None:
            addresses = [literal]
        else:
            try:
                addresses = parse_answers(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
            except socket.gaierror as e:
                raise _lookup_error(host, e) from e
        *fallbacks, last = _vetted(host, _require_this_server(host, addresses), allow_private=self._allow_private)
        options = {"timeout": timeout, "local_address": local_address, "socket_options": socket_options}
        for ip in fallbacks:
            with contextlib.suppress(httpcore.ConnectError, httpcore.ConnectTimeout):
                return self._inner.connect_tcp(str(ip), port, **options)
        return self._inner.connect_tcp(str(last), port, **options)

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: SocketOptions | None = None
    ) -> httpcore.NetworkStream:
        raise EndpointRefused("A model endpoint cannot be a unix socket.")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def _as_url(endpoint: str) -> httpx.URL:
    return httpx.URL(endpoint if _URL_SCHEME.match(endpoint) else f"http://{endpoint}")


def env_proxy_applies(endpoint: str | None) -> bool:
    """Whether an httpx client that trusts the environment sends requests for *endpoint*
    through an ``HTTP(S)_PROXY``, honouring ``NO_PROXY`` the way httpx does."""
    if not endpoint:
        return False
    try:
        url = _as_url(endpoint)
    except httpx.InvalidURL:
        return False
    mounts = sorted((URLPattern(pattern), proxy) for pattern, proxy in get_environment_proxies().items())
    for pattern, proxy in mounts:
        if pattern.matches(url):
            return proxy is not None
    return False


def backend_wraps(backend: object, kind: type | tuple[type, ...]) -> bool:
    """Whether ``kind`` is anywhere in a chain of network-backend wrappers. SDKs share one cached client across models,
    and two guards wrap its backend in turn: checking only the outermost layer let each re-wrap the other on every
    model build, until a new connection overflowed the stack."""
    while backend is not None:
        if isinstance(backend, kind):
            return True
        backend = getattr(backend, "_inner", None)
    return False


@functools.cache
def _note_proxied(host: str) -> None:
    logger.info(
        "Model endpoint %r is reached through an HTTP(S)_PROXY, which looks the name up itself, "
        "so the proxy must enforce egress rules",
        host,
    )


def _refusal_behind_proxy(
    host: str, infos: list[tuple[Any, ...]] | None, *, allow_private: bool, typed: bool,
) -> str | None:
    """Why a request for *host* may not be handed to the proxy, or None. *infos* is this server's lookup of the
    name (None: it has none); *typed* is False for a vendor's own address, which nobody entered."""
    from app.agents.mcp.url_guard import PROXY_ALLOWED_HOSTS_ENV, proxy_sends_name

    literal = literal_ip(host)
    addresses = [literal] if literal is not None else parse_answers(infos or [])
    if addresses:
        reason = address_refusal(addresses, allow_private=allow_private)
        return f"Model endpoint {host!r} resolves to {reason}." if reason else None
    if not typed or proxy_sends_name(host):
        return None
    return (
        f"Model endpoint {host!r} can't be looked up on this server. To let the proxy look it up, add it to "
        f"{PROXY_ALLOWED_HOSTS_ENV}."
    )


def _is_this_server(host: str, infos: list[tuple[Any, ...]] | None) -> bool:
    """A loopback name handed to a proxy would mean the proxy's own loopback."""
    literal = literal_ip(host)
    addresses = [literal] if literal is not None else parse_answers(infos or [])
    return any((getattr(ip, "ipv4_mapped", None) or ip).is_loopback for ip in addresses)


# Request extension: the check found the name pointing to this server.
_THIS_SERVER = "pipeshub_this_server"
# The host this request's check found pointing to this server: dialled from here, only this server will do.
_this_server_only: ContextVar[str | None] = ContextVar("model_egress_this_server_only", default=None)


def _require_this_server(host: str, addresses: list[IPAddress]) -> list[IPAddress]:
    """*addresses* for a direct dial of *host*, narrowed to this server's when the request's check found it
    pointing here: the name can move between that check and the dial."""
    if _this_server_only.get() != host:
        return addresses
    local = [ip for ip in addresses if (getattr(ip, "ipv4_mapped", None) or ip).is_loopback]
    if not local:
        raise httpcore.ConnectError(f"Model endpoint {host!r} no longer points to this server; try again.")
    return local


# Lookups still waiting for an answer, so that requests for one hanging name share a thread.
_pending_lookups: dict[str, tuple[threading.Thread, list[list[tuple[Any, ...]]]]] = {}
_pending_lookups_lock = threading.Lock()
# During a DNS outage each new name would otherwise keep a thread; past this many, a name has no answer.
_MAX_PENDING_LOOKUPS = 64


def _lookup_within(host: str, seconds: float | None) -> list[tuple[Any, ...]] | None:
    """This server's lookup of *host*; None when it has no answer within *seconds* (None: no limit)."""
    def resolve() -> None:
        try:
            with contextlib.suppress(OSError, UnicodeError):
                found.append(socket.getaddrinfo(host, None, type=socket.SOCK_STREAM))
        finally:
            with _pending_lookups_lock:
                _pending_lookups.pop(host, None)

    with _pending_lookups_lock:
        if host in _pending_lookups:
            worker, found = _pending_lookups[host]
        elif len(_pending_lookups) >= _MAX_PENDING_LOOKUPS:
            return None
        else:
            # getaddrinfo cannot be interrupted: a daemon thread is left behind rather than waited for.
            worker, found = threading.Thread(target=resolve, daemon=True), []
            worker.start()  # before it is stored: a thread that cannot start must not be waited for later
            _pending_lookups[host] = worker, found
    worker.join(seconds)
    return found[0] if found else None


def _lookup_budget(request: httpx.Request) -> float | None:
    """How long the lookup before a proxied request may take: half its connect timeout, so that looking up
    and then connecting stay within it. None: the request has no connect timeout."""
    # A request sent again (an auth retry) starts from its own timeout, not from what the last lookup left.
    connect = request.extensions.setdefault("pipeshub_connect_timeout", request.extensions.get("timeout", {}).get("connect"))
    return None if connect is None else connect / 2


def _charge_lookup(request: httpx.Request, started: float) -> None:
    """Take the time the lookup used off the connect timeout."""
    connect = request.extensions.get("pipeshub_connect_timeout")
    if connect is not None:
        left = max(connect - (time.monotonic() - started), connect / 2)
        request.extensions["timeout"] = {**request.extensions["timeout"], "connect": left}


def _refuse(request: httpx.Request, reason: str | None) -> None:
    if reason is not None:
        logger.warning("Refused to send a model request through the proxy: %s", reason)
        raise httpx.ConnectError(reason, request=request) from EndpointRefused(reason)


class _ProxyOrThisServer(httpx.BaseTransport):
    """A client's proxy transport, or the client's own for a request whose check found its name pointing here.
    The request carries the choice, so another request on the same client cannot change it."""

    def __init__(self, proxy: httpx.BaseTransport, client: httpx.Client) -> None:
        self.proxy, self._client = proxy, client

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        transport = self._client._transport if request.extensions.get(_THIS_SERVER) else self.proxy
        return transport.handle_request(request)

    def close(self) -> None:
        self.proxy.close()


class _AsyncProxyOrThisServer(httpx.AsyncBaseTransport):
    """``_ProxyOrThisServer`` for an async client."""

    def __init__(self, proxy: httpx.AsyncBaseTransport, client: httpx.AsyncClient) -> None:
        self.proxy, self._client = proxy, client

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        transport = self._client._transport if request.extensions.get(_THIS_SERVER) else self.proxy
        return await transport.handle_async_request(request)

    async def aclose(self) -> None:
        await self.proxy.aclose()


def _route_per_request(client: httpx.Client | httpx.AsyncClient) -> None:
    router = _AsyncProxyOrThisServer if isinstance(client, httpx.AsyncClient) else _ProxyOrThisServer
    # A copied client carries the original's routers, which would dial through the original.
    client._mounts = {
        pattern: None if transport is None else router(getattr(transport, "proxy", transport), client)
        for pattern, transport in client._mounts.items()
    }


def _check_proxied_requests(client: httpx.Client | httpx.AsyncClient, endpoint: str | None) -> None:
    """A proxied request never reaches the guarded backend, so its host is checked before it leaves."""
    allow_private = private_allowed_for(endpoint)
    typed = bool(endpoint)

    _route_per_request(client)

    def proxied(request: httpx.Request) -> bool:
        _this_server_only.set(None)
        # A request sent again (an auth retry) is routed afresh.
        request.extensions.pop(_THIS_SERVER, None)
        return client._transport_for_url(request.url) is not client._transport

    def route(request: httpx.Request, *, this_server: bool) -> None:
        if this_server:
            request.extensions[_THIS_SERVER] = True
            # The name can move before the dial.
            _this_server_only.set(request.url.raw_host.decode("ascii"))

    if isinstance(client, httpx.AsyncClient):
        async def check(request: httpx.Request) -> None:
            if not proxied(request):
                return
            host, infos = request.url.host, None
            if literal_ip(host) is None:
                started, budget = time.monotonic(), _lookup_budget(request)
                with anyio.move_on_after(budget), contextlib.suppress(OSError, UnicodeError):
                    infos = await anyio.getaddrinfo(host, None, type=socket.SOCK_STREAM)
                _charge_lookup(request, started)
            _refuse(request, _refusal_behind_proxy(host, infos, allow_private=allow_private, typed=typed))
            route(request, this_server=_is_this_server(host, infos))
    else:
        def check(request: httpx.Request) -> None:
            if not proxied(request):
                return
            host, infos = request.url.host, None
            if literal_ip(host) is None:
                started, budget = time.monotonic(), _lookup_budget(request)
                infos = _lookup_within(host, budget)
                _charge_lookup(request, started)
            _refuse(request, _refusal_behind_proxy(host, infos, allow_private=allow_private, typed=typed))
            route(request, this_server=_is_this_server(host, infos))

    check._egress_check = True  # type: ignore[attr-defined]
    hooks = client.event_hooks
    # A copied client carries the original's check, which asks the original's mounts.
    hooks["request"] = [h for h in hooks.get("request", []) if not getattr(h, "_egress_check", False)] + [check]
    client.event_hooks = hooks


def _dial_internal_directly(client: httpx.Client | httpx.AsyncClient, url: httpx.URL) -> None:
    """A proxy cannot reach a bare service name or a private address on this server's network."""
    if is_internal_name(url.host) and client._transport_for_url(url) is not client._transport:
        _mount_direct(client, url)


def _mount_pattern(url: httpx.URL) -> URLPattern:
    return URLPattern(f"all://[{url.host}]" if ":" in url.host else f"all://{url.host}")


def _mount_direct(client: httpx.Client | httpx.AsyncClient, url: httpx.URL) -> None:
    """Take *url*'s host off the proxy, to the client's own (guarded) transport."""
    pattern = _mount_pattern(url)
    client._mounts = dict(sorted({**client._mounts, pattern: None}.items()))
    mounted = getattr(client, "_egress_direct_mounts", ())
    if pattern not in mounted:
        client._egress_direct_mounts = (*mounted, pattern)


def guard_httpx_client(client: httpx.Client | httpx.AsyncClient, endpoint: str | None) -> None:
    """Stop *client* following redirects and make its direct connections dial only checked addresses.

    Proxy mounts are left in place so ``HTTP(S)_PROXY`` keeps working; the proxy does its own lookup.
    With a ``PIPESHUB_*`` proxy, each proxied request is checked first and an internal endpoint is taken
    off the proxy.

    Something that is not an httpx client (an SDK that changed what it holds, or a test
    double) is logged and left alone; tests/unit/utils/test_model_egress.py fails if a real
    SDK client stops being guarded.

    Raises:
        TypeError: when an httpx client's transport is not httpx's own connection pool, so the
            guard cannot be installed. Failing here beats calling the endpoint unguarded.
    """
    if not isinstance(client, (httpx.Client, httpx.AsyncClient)):
        # Host and port only, as the other lines here: user info, path, query and fragment can each carry a token.
        shown = endpoint and (
            urlsplit(redact_url(endpoint if _URL_SCHEME.match(endpoint) else f"http://{endpoint}")).netloc
            or "<redacted-url>"
        )
        logger.error("Cannot guard the connections of %s for model endpoint %r", type(client).__name__, shown)
        return
    client.follow_redirects = False
    pool = getattr(client._transport, "_pool", None)
    allow_private = private_allowed_for(endpoint)
    if isinstance(pool, httpcore.AsyncConnectionPool):
        if not backend_wraps(pool._network_backend, VettedAsyncBackend):
            pool._network_backend = VettedAsyncBackend(pool._network_backend, allow_private=allow_private)
    elif isinstance(pool, httpcore.ConnectionPool):
        if not backend_wraps(pool._network_backend, VettedSyncBackend):
            pool._network_backend = VettedSyncBackend(pool._network_backend, allow_private=allow_private)
    else:
        raise TypeError(f"Cannot guard the connections of {type(client).__name__}: unexpected transport")
    if endpoint:
        try:
            url = _as_url(endpoint)
        except httpx.InvalidURL:
            return
        if managed(os.environ):
            _dial_internal_directly(client, url)
        if client._transport_for_url(url) is not client._transport:
            _note_proxied(url.host)
    if managed(os.environ):
        _check_proxied_requests(client, endpoint)


def guarded_async_client(endpoint: str | None, *, timeout: float) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` for calling *endpoint*, guarded by ``guard_httpx_client``."""
    client = httpx.AsyncClient(timeout=timeout)
    guard_httpx_client(client, endpoint)
    return client


def _vetted_urllib3_addresses(connection: Any, *, allow_private: bool) -> list[IPAddress]:  # noqa: ANN401
    from urllib3.exceptions import NameResolutionError, NewConnectionError

    host = connection._dns_host
    literal = literal_ip(host)
    if literal is not None:
        addresses = [literal]
    else:
        try:
            addresses = parse_answers(socket.getaddrinfo(host, connection.port, type=socket.SOCK_STREAM))
        except socket.gaierror as e:
            raise NameResolutionError(connection.host, connection, e) from e
    if not addresses:
        raise NewConnectionError(connection, f"Model endpoint {connection.host!r} does not resolve to any address")
    reason = address_refusal(addresses, allow_private=allow_private)
    if reason is not None:
        logger.warning("Refused to connect to model endpoint %r: it resolves to %s", connection.host, reason)
        raise NewConnectionError(connection, f"Model endpoint {connection.host!r} resolves to {reason}.")
    return addresses


def _vetted_new_conn(connection: Any, *, allow_private: bool) -> socket.socket:  # noqa: ANN401
    """urllib3's ``HTTPConnection._new_conn`` dialing only checked addresses. ``_dns_host`` is left as it is:
    ``host``, and with it SNI and the certificate check, is derived from it."""
    from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
    from urllib3.util import connection as urllib3_connection

    failure: Exception | None = None
    for ip in _vetted_urllib3_addresses(connection, allow_private=allow_private):
        try:
            sock = urllib3_connection.create_connection(
                (str(ip), connection.port),
                connection.timeout,
                source_address=connection.source_address,
                socket_options=connection.socket_options,
            )
        except TimeoutError as e:
            failure = ConnectTimeoutError(
                connection, f"Connection to {connection.host} timed out. (connect timeout={connection.timeout})"
            )
            failure.__cause__ = e
        except OSError as e:
            failure = NewConnectionError(connection, f"Failed to establish a new connection: {e}")
            failure.__cause__ = e
        else:
            return sock
    raise failure  # type: ignore[misc]  # the vetted list is never empty


@functools.cache
def _vetted_botocore_pool_classes(*, allow_private: bool) -> dict[str, type]:
    from botocore.awsrequest import (
        AWSHTTPConnection,
        AWSHTTPConnectionPool,
        AWSHTTPSConnection,
        AWSHTTPSConnectionPool,
    )

    def _new_conn(self: Any) -> socket.socket:  # noqa: ANN401
        return _vetted_new_conn(self, allow_private=allow_private)

    http_conn = type("VettedAWSHTTPConnection", (AWSHTTPConnection,), {"_new_conn": _new_conn})
    https_conn = type("VettedAWSHTTPSConnection", (AWSHTTPSConnection,), {"_new_conn": _new_conn})
    return {
        "http": type("VettedAWSHTTPConnectionPool", (AWSHTTPConnectionPool,), {"ConnectionCls": http_conn}),
        "https": type("VettedAWSHTTPSConnectionPool", (AWSHTTPSConnectionPool,), {"ConnectionCls": https_conn}),
    }


def guard_botocore_client(client: Any, endpoint: str | None) -> None:  # noqa: ANN401
    """Make a botocore client's direct connections dial only checked addresses, as
    ``guard_httpx_client`` does for httpx: botocore resolves the name again for every new
    connection, so a check made when the model was built or saved does not hold.

    Requests botocore sends through an ``HTTP(S)_PROXY`` keep the proxy's own lookup; with a
    ``PIPESHUB_*`` proxy they are checked before they leave.

    Raises:
        TypeError: when the client does not hold botocore's urllib3 session (private API,
            pinned by tests/unit/utils/test_model_egress.py). Failing here beats calling the
            endpoint unguarded.
    """
    from botocore.httpsession import URLLib3Session

    session = getattr(getattr(client, "_endpoint", None), "http_session", None)
    manager = getattr(session, "_manager", None)
    if not isinstance(session, URLLib3Session) or manager is None:
        raise TypeError(f"Cannot guard the connections of {type(client).__name__}: unexpected HTTP session")
    manager.pool_classes_by_scheme = _vetted_botocore_pool_classes(allow_private=private_allowed_for(endpoint))
    manager.clear()

    def check_proxied(request: Any, **_: Any) -> None:  # noqa: ANN401
        if not session._proxy_config.proxy_url_for(request.url):
            return
        host, infos = urlsplit(request.url).hostname or "", None
        if literal_ip(host) is None:
            infos = _lookup_within(host, client.meta.config.connect_timeout)
        reason = _refusal_behind_proxy(
            host, infos, allow_private=private_allowed_for(endpoint), typed=bool(endpoint),
        )
        if reason is None and _is_this_server(host, infos):
            reason = f"Model endpoint {host!r} is this server. Add it to PIPESHUB_NO_PROXY to reach it directly."
        if reason is not None:
            logger.warning("Refused to send a model request through the proxy: %s", reason)
            raise EndpointRefused(reason)

    if managed(os.environ):
        client.meta.events.register("before-send", check_proxied, unique_id="pipeshub-proxied-address")
    if endpoint and session._proxy_config.proxy_url_for(endpoint):
        _note_proxied(_as_url(endpoint).host)
