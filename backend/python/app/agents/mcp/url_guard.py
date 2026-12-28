"""SSRF guard for every server-side request to an MCP server or its OAuth token endpoint.

Built on the shared blocked-address policy in `app.utils.url_fetcher` and the address
pinning in `app.utils.public_http`. Two MCP-specific rules on top:

- Admin-configured servers may sit on the deployment's own network (RFC1918, ULA, CGNAT)
  unless `MCP_ALLOW_PRIVATE_NETWORK_URLS=false`. Loopback, link-local and cloud metadata
  addresses are always refused.
- Every request stays on the configured origin. A custom auth header would otherwise be
  handed to whatever host a redirect points at: httpx only strips `Authorization` on a
  cross-origin hop. (The mcp SDK refuses cross-origin redirects too; the guard doesn't rely
  on it.)

Behind an environment proxy (`HTTPS_PROXY`, honouring `NO_PROXY`) the request is still
pinned: the proxy is asked to connect to the checked address (CONNECT <ip>:<port>, or an
absolute URL naming the address for plain http), while the host name is kept for TLS and the
`Host` header. Left to resolve the name itself, the proxy could connect wherever the name
points by then. Only hosts listed in `PIPESHUB_PROXY_ALLOWED_HOSTS` go to the proxy by name:
a name that doesn't resolve here (pods that reach the internet only through the proxy), or
one a proxy that filters by domain must see. Those get the static checks (scheme, literal
addresses, blocked hostnames) and, when the name does resolve, the address checks.
"""
from __future__ import annotations

import asyncio
import functools
import ipaddress
import logging
import os
import ssl
import time
import urllib.request
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import urlsplit

import httpx
import httpx2

from app.agents.mcp import wire
from app.agents.mcp.errors import MCPUrlBlockedError
from app.harness.mcp_hub.ssrf import address_rule
from app.utils.env_utils import env_bool
from app.utils.error_class import error_text
from app.utils.public_http import UnsafeUrlError, plan_hop
from app.utils.url_fetcher import (
    BlockedAddressError,
    FetchError,
    PublicTarget,
    UnresolvableHostError,
    announce_refused,
    check_http_url_without_resolving,
    resolve_public_http_target,
)
from app.utils.url_redaction import redact_url
from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

__all__ = [
    "MCPUrlBlockedError",
    "GuardedTransport",
    "PROXY_ALLOWED_HOSTS_ENV",
    "ProxyNameRefusedError",
    "MCPUrlPolicy",
    "McpGuardedTransport",
    "PerOriginGuardedTransport",
    "assert_mcp_url_allowed",
    "bracket_ipv6_through_proxy",
    "check_mcp_url",
    "check_mcp_url_at_save",
    "guarded_mcp_http_client",
    "guarded_mcp_http_client_factory",
    "private_network_allowed",
    "proxy_gateway_failure",
    "proxy_sends_name",
    "proxy_tls_context",
]

PRIVATE_NETWORK_ENV = "MCP_ALLOW_PRIVATE_NETWORK_URLS"
# Hosts a request through an environment proxy may name instead of the checked address:
# comma-separated, exact (`mcp.example.com`) or a subdomain wildcard (`*.example.com`).
PROXY_ALLOWED_HOSTS_ENV = "PIPESHUB_PROXY_ALLOWED_HOSTS"


class ProxyNameRefusedError(MCPUrlBlockedError):
    """A host that doesn't resolve here, behind a proxy that would resolve it, and not listed."""


def proxy_sends_name(host: Optional[str]) -> bool:
    """Whether a request through an environment proxy names `host` rather than its checked address."""
    if not host:
        return False
    host = host.lower().removesuffix(".")
    for raw in os.environ.get(PROXY_ALLOWED_HOSTS_ENV, "").split(","):
        entry = raw.strip().lower().removesuffix(".")
        if not entry:
            continue
        if entry.startswith("*."):
            if host.endswith(entry[1:]):
                return True
        elif host == entry:
            return True
    return False


_PROXY_GATEWAY_STATUSES = frozenset({502, 504})
_REPEATABLE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def proxy_gateway_failure(method: str, scheme: str, status: int, *, body_replayable: bool) -> bool:
    """Whether a response to a plain-http request through a proxy is worth trying the next
    checked address for: the proxy answering that it could not reach this one.

    A plain-http request is not tunnelled, so the proxy sends a 502 or 504 when it can't reach
    the address, where an https one gets a refused CONNECT. That answer looks the same as an
    origin's own 502 or 504 relayed by the proxy, so only a method that is safe to send twice
    (GET, HEAD, OPTIONS) moves on. A body the proxy already forwarded is never sent again, and
    one that can't be read twice (a stream, not bytes) keeps the first answer.
    """
    return (
        body_replayable and scheme == "http" and status in _PROXY_GATEWAY_STATUSES
        and method.upper() in _REPEATABLE_METHODS
    )


def _proxy_name_refused(url: str, host: str) -> ProxyNameRefusedError:
    logger.warning("Blocked outbound request to %s: not resolvable here and not in %s", redact_url(url), PROXY_ALLOWED_HOSTS_ENV)
    return ProxyNameRefusedError(
        f"The server name {host!r} can't be looked up on this server, and requests through the proxy "
        f"only go to addresses checked here. To let the proxy look it up, add it to {PROXY_ALLOWED_HOSTS_ENV}."
    )


def private_network_allowed(instance: Any = None) -> bool:  # noqa: ANN401
    """Whether `instance`'s URLs may resolve to private-network addresses.

    `instance` is the stored record (dict) or an `MCPServerConfig`. A user's personal
    instance never may: any user can create one, so it gets the public-only policy. An
    admin-created instance follows the deployment setting.
    """
    scope = instance.get("scope") if isinstance(instance, dict) else getattr(instance, "scope", None)
    if scope == "personal":
        return False
    return env_bool(PRIVATE_NETWORK_ENV, True)


def _hostname(url: Optional[str]) -> Optional[str]:
    try:
        host = urlsplit(url or "").hostname
    except ValueError:
        return None
    return host.lower().removesuffix(".") if host else None


@dataclass(frozen=True)
class MCPUrlPolicy:
    """Which URLs may resolve to private-network addresses.

    Only hosts an instance was configured with — its server URL and, for OAuth, the
    authorization and token URLs typed in (or fixed by the catalog template). A URL the
    remote server hands back in its OAuth metadata (an authorization server, a registration
    or token endpoint) is public-only unless it is on one of those hosts, so a server can't
    steer our requests into the deployment's network. A private MCP server whose OAuth server
    sits on another private host needs that host entered as the authorization/token URL.
    """

    allow_private: bool
    trusted_hosts: frozenset[str] = frozenset()

    @classmethod
    def for_instance(cls, instance: Any) -> "MCPUrlPolicy":  # noqa: ANN401
        record = instance if isinstance(instance, dict) else {}
        hosts = {_hostname(record.get(key)) for key in ("url", "authorizationUrl", "tokenUrl")}
        return cls(private_network_allowed(instance), frozenset(h for h in hosts if h))

    def private_ok(self, url: str) -> bool:
        return self.allow_private and _hostname(url) in self.trusted_hosts


_ADDRESS_NOT_ALLOWED = {
    True: (
        "The MCP server URL is not allowed: it must be an http(s) URL that does not point to "
        "a loopback, link-local or cloud metadata address."
    ),
    False: "The MCP server URL is not allowed: it must be a public http(s) URL.",
}
_LEFT_ORIGIN = "The MCP server redirected to a different host, which is not allowed."
_HOST_NOT_FOUND = (
    "The MCP server's host name couldn't be looked up. Check the server URL; if it is right, try again in a moment."
)
# How long a checked address is used before the name is looked up and checked again: a
# long-lived client must follow a host that moves, and every new answer is checked.
_RESOLVE_TTL_SECONDS = 300.0
# The stand-in status for a request that failed in the transport (see `McpGuardedTransport`).
_STAND_IN_STATUS = 502


def _blocked(url: str, reason: str, message: str) -> MCPUrlBlockedError:
    logger.warning("Blocked outbound request to %s: %s", redact_url(url), reason)
    return MCPUrlBlockedError(message)


async def assert_mcp_url_allowed(url: str, *, allow_private: bool) -> PublicTarget:
    """Resolve `url` and check every address against the policy; the returned target is
    what a connection should be pinned to."""
    try:
        # Public-only also means globally routable: CGNAT (100.64/10, used by Tailscale)
        # reaches the deployment's network as surely as RFC1918 does.
        target = await asyncio.to_thread(
            resolve_public_http_target, url, block_non_global=not allow_private, allow_private=allow_private,
        )
    except UnresolvableHostError as e:
        # Still an `MCPUrlBlockedError`, whose callers read this cause (a proxy may resolve the name),
        # but neither logged nor worded as a refusal: nothing was refused, the lookup failed.
        logger.info("Outbound request to %s not sent: %s", redact_url(url), error_text(e))
        raise MCPUrlBlockedError(_HOST_NOT_FOUND) from e
    except FetchError as e:
        raise _blocked(url, str(e), _ADDRESS_NOT_ALLOWED[allow_private]) from e
    # With MCP_HUB on (P2.8) the deployment's stricter rule too: a private address only where
    # PIPESHUB_BLOCK_PRIVATE_ADDRESSES / MCP_PRIVATE_NETWORKS allow it.
    rule = address_rule()
    if rule.pinned and (refused := next((ip for ip in target.addresses if rule.refuses(ip)), None)) is not None:
        announce_refused(refused)
        # A refused address like the static check's: `refused_address` reads the cause to say so.
        raise _blocked(url, f"{refused} is refused with MCP_HUB on", _ADDRESS_NOT_ALLOWED[allow_private]) from BlockedAddressError(
            f"Blocked unsafe URL address: {refused}",
        )
    return target


async def check_mcp_url(url: str, *, allow_private: bool) -> None:
    """The check before a request whose connection may go through an environment proxy: a
    name we can't resolve is left to the proxy, having passed the static checks, only when it
    is listed in `PIPESHUB_PROXY_ALLOWED_HOSTS`."""
    try:
        await assert_mcp_url_allowed(url, allow_private=allow_private)
    except MCPUrlBlockedError as e:
        if not (isinstance(e.__cause__, UnresolvableHostError) and _env_proxy_for(httpx.URL(url))):
            raise
        host = _hostname(url) or ""
        if not proxy_sends_name(host):
            raise _proxy_name_refused(url, host) from e.__cause__


def check_mcp_url_at_save(url: str, *, allow_private: bool) -> None:
    """Save-time check with no DNS lookup, so a resolver hiccup never blocks saving an
    instance. Every connection is still checked (`check_mcp_url`, `GuardedTransport`)."""
    try:
        check_http_url_without_resolving(url, block_non_global=not allow_private, allow_private=allow_private)
    except FetchError as e:
        raise _blocked(url, str(e), _ADDRESS_NOT_ALLOWED[allow_private]) from e


def _origin(url: Any) -> tuple[str, str, Optional[int]]:  # noqa: ANN401
    default_port = {"http": 80, "https": 443}.get(url.scheme)
    return url.scheme, url.host, url.port or default_port


def _env_proxy_for(url: Any) -> Optional[str]:  # noqa: ANN401
    """The environment proxy httpx would have used for `url`, if any. The guard sends through
    it itself, still pinned to the checked address (see `proxy_tls_context`)."""
    proxies = urllib.request.getproxies()
    if not proxies or urllib.request.proxy_bypass(url.host):
        return None
    return proxies.get(url.scheme) or proxies.get("all")


@functools.lru_cache(maxsize=4)
def _ssl_context_for(cert_file: Optional[str], cert_dir: Optional[str]) -> ssl.SSLContext:
    return httpx.create_ssl_context()


def _verify_context() -> ssl.SSLContext:
    """Certificates checked the way httpx checks them by default (certifi, or `SSL_CERT_FILE` /
    `SSL_CERT_DIR`): httpx2 would otherwise use the OS trust store, which a container may not have
    or may not hold a company's CA. Loading the bundle takes about 0.2 s, on the event loop, so
    the context is built once per certificate setting and shared."""
    return _ssl_context_for(os.environ.get("SSL_CERT_FILE"), os.environ.get("SSL_CERT_DIR"))


class _NamedPeerContext(ssl.SSLContext):
    """TLS that names `peer_name` when it is asked to name an address.

    Through a proxy, httpcore's tunnel takes the TLS server name from the URL host, which
    the guard has replaced with the checked address, and ignores the `sni_hostname`
    extension the direct path honours. Without this the certificate would be checked
    against the address and fail. Only an address literal is renamed, so a connection that
    already names a host is left as it is.
    """

    peer_name: str = ""

    def _named(self, server_hostname: Any) -> Any:  # noqa: ANN401 - str, bytes (anyio passes bytes) or None
        name = server_hostname.decode("ascii") if isinstance(server_hostname, bytes) else server_hostname
        try:
            ipaddress.ip_address((name or "").strip("[]"))
        except ValueError:
            return server_hostname
        return self.peer_name or server_hostname

    def wrap_bio(self, incoming: Any, outgoing: Any, server_side: bool = False, server_hostname: Any = None, session: Any = None) -> Any:  # noqa: ANN401, FBT001, FBT002 - ssl's signature
        return super().wrap_bio(incoming, outgoing, server_side=server_side, server_hostname=self._named(server_hostname), session=session)

    def wrap_socket(self, sock: Any, *args: Any, server_hostname: Any = None, **kwargs: Any) -> Any:  # noqa: ANN401 - ssl's signature
        return super().wrap_socket(sock, *args, server_hostname=self._named(server_hostname), **kwargs)


@functools.lru_cache(maxsize=256)
def _named_peer_context(peer_name: str, cert_file: Optional[str], cert_dir: Optional[str]) -> ssl.SSLContext:
    # Built as `ssl.create_default_context` builds httpx's context, so verification is the same.
    context = _NamedPeerContext(ssl.PROTOCOL_TLS_CLIENT)
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    if cert_file:
        context.load_verify_locations(cafile=cert_file)
    elif cert_dir:
        context.load_verify_locations(capath=cert_dir)
    else:
        import certifi

        context.load_verify_locations(cafile=certifi.where())
    context.peer_name = peer_name
    return context


def proxy_tls_context(url: Any) -> ssl.SSLContext:  # noqa: ANN401
    """The certificate check for a guard that sends through an environment proxy: the proxy
    connects to the checked address, and the certificate is still checked against the host's
    name. Pass it as `verify` to the transport behind a proxied guard. Built once per host."""
    if isinstance(url, str):
        url = httpx.URL(url)
    # The ASCII (IDNA) form, as TLS sends it; `plan_hop` names the host the same way.
    host = url.raw_host.decode("ascii")
    return _named_peer_context(host, os.environ.get("SSL_CERT_FILE"), os.environ.get("SSL_CERT_DIR"))


class _BracketedAddressPool:
    """The connection pool behind a proxied transport, with an IPv6 address in brackets.

    httpx hands httpcore the bare host, and httpcore writes it into what the proxy reads:
    `CONNECT 2001:db8::1:443`, or `GET http://2001:db8::1:80/` for plain http, which no
    proxy can split into address and port. Bracketed, both come out right. TLS still names
    the host: `_NamedPeerContext` reads the address through the brackets.
    """

    def __init__(self, pool: Any) -> None:  # noqa: ANN401
        self._pool = pool

    async def handle_async_request(self, request: Any) -> Any:  # noqa: ANN401
        url = request.url
        if b":" in url.host and not url.host.startswith(b"["):
            request.url = type(url)(scheme=url.scheme, host=b"[%b]" % url.host, port=url.port, target=url.target)
        return await self._pool.handle_async_request(request)

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._pool, name)


def bracket_ipv6_through_proxy(transport: Any) -> Any:  # noqa: ANN401
    """`transport`, an `AsyncHTTPTransport` with a proxy, sending a pinned IPv6 address to the
    proxy in a form it can read (see `_BracketedAddressPool`)."""
    transport._pool = _BracketedAddressPool(transport._pool)
    return transport


def _inner_transport(lib: Any, proxy: Optional[str], url: Any = None) -> Any:  # noqa: ANN401
    """The real transport behind a guard; through a proxy, the check that names `url`'s host."""
    if not proxy:
        return lib.AsyncHTTPTransport(verify=_verify_context())
    verify = proxy_tls_context(url) if url is not None else _verify_context()
    return bracket_ipv6_through_proxy(lib.AsyncHTTPTransport(proxy=proxy, verify=verify))


def _guarded_transport_class(lib: Any) -> type:  # noqa: ANN401
    """The guard for one HTTP library: `httpx` for our own OAuth and discovery requests,
    `httpx2` for MCP traffic (the mcp SDK's library). Their classes don't mix, so each gets
    its own transport; the logic is this one."""

    class _GuardedTransport(lib.AsyncBaseTransport):
        """Refuses any request off `base_url`'s origin and pins the rest to the address the
        policy validated, looked up again every few minutes, through an environment proxy
        too. A host listed in `PIPESHUB_PROXY_ALLOWED_HOSTS` goes to the proxy by name, except
        for a client that must reach public addresses only (`public_only`, such as a personal
        connector's): the proxy's own lookup is not checked, so that client is always pinned
        and a name it cannot resolve here is not sent."""

        def __init__(
            self,
            base_url: str,
            *,
            allow_private: bool,
            inner: Optional[Any] = None,  # noqa: ANN401
            public_only: bool = False,
        ) -> None:
            self._base_url = base_url
            self._origin = _origin(lib.URL(base_url))
            self._public_only = public_only
            self._allow_private = allow_private and not public_only
            url = lib.URL(base_url)
            proxy = _env_proxy_for(url)
            self._proxied = proxy is not None
            self._pin = public_only or not (self._proxied and proxy_sends_name(url.host))
            self._inner = inner or _inner_transport(lib, proxy, url)
            self._target: Optional[PublicTarget] = None
            self._resolved_at = 0.0
            self._name_checked_at: Optional[float] = None
            self._resolve_lock = asyncio.Lock()

        async def _resolved_target(self) -> PublicTarget:
            async with self._resolve_lock:
                if self._target is None or time.monotonic() - self._resolved_at > _RESOLVE_TTL_SECONDS:
                    try:
                        self._target = await assert_mcp_url_allowed(self._base_url, allow_private=self._allow_private)
                    except MCPUrlBlockedError as e:
                        if self._proxied and not self._public_only and isinstance(e.__cause__, UnresolvableHostError):
                            raise _proxy_name_refused(self._base_url, self._origin[1]) from e.__cause__
                        raise
                    self._resolved_at = time.monotonic()
                return self._target

        async def _checked_for_proxy(self) -> None:
            async with self._resolve_lock:
                at = self._name_checked_at
                if at is None or time.monotonic() - at > _RESOLVE_TTL_SECONDS:
                    await check_mcp_url(self._base_url, allow_private=self._allow_private)
                    self._name_checked_at = time.monotonic()

        async def handle_async_request(self, request: Any) -> Any:  # noqa: ANN401
            if _origin(request.url) != self._origin:
                raise _blocked(str(request.url), f"left the configured origin {redact_url(self._base_url)}", _LEFT_ORIGIN)
            if not self._pin:
                await self._checked_for_proxy()
                return await self._inner.handle_async_request(request)
            target = await self._resolved_target()
            # Every address passed the check; a dual-stack host can list an unreachable one
            # first, so a failed connect (nothing sent yet) moves on to the next. Through a
            # proxy that is a refused CONNECT, which also comes before any byte of the request,
            # or, for plain http, the proxy's 502 or 504 (see `proxy_gateway_failure`).
            last_error: Optional[Exception] = None
            addresses = target.addresses
            for n, address in enumerate(addresses, start=1):
                try:
                    response = await self._inner.handle_async_request(self._pinned(request, replace(target, addresses=(address,))))
                except (lib.ConnectError, lib.ConnectTimeout, lib.ProxyError) as e:
                    last_error = e
                    continue
                if n < len(addresses) and self._proxied and proxy_gateway_failure(
                    request.method, request.url.scheme, response.status_code,
                    body_replayable=isinstance(request.stream, lib.ByteStream),
                ):
                    await response.aclose()
                    continue
                return response
            raise last_error or lib.ConnectError("no address to connect to", request=request)

        def _pinned(self, request: Any, target: PublicTarget) -> Any:  # noqa: ANN401
            try:
                plan = plan_hop(str(request.url), target)
            except UnsafeUrlError as e:
                raise _blocked(str(request.url), str(e), _ADDRESS_NOT_ALLOWED[self._allow_private]) from e
            headers = lib.Headers(request.headers)
            headers.update(plan.headers)
            return lib.Request(
                request.method,
                str(plan.request_url),
                headers=headers,
                stream=request.stream,
                extensions={**request.extensions, **plan.extensions},
            )

        async def aclose(self) -> None:
            await self._inner.aclose()

    return _GuardedTransport


GuardedTransport = _guarded_transport_class(httpx)
GuardedTransport.__name__ = GuardedTransport.__qualname__ = "GuardedTransport"
_McpGuardedBase = _guarded_transport_class(httpx2)


# Failures before any byte of the request left: nothing can have run.
_NOT_SENT = (
    MCPUrlBlockedError,
    httpx2.ConnectError,
    httpx2.ConnectTimeout,
    httpx2.PoolTimeout,
    httpx2.ProxyError,
    httpx2.UnsupportedProtocol,
    httpx2.LocalProtocolError,
)


class McpGuardedTransport(_McpGuardedBase):
    """The guard for MCP traffic. A request that fails in the transport is answered with a
    stand-in 502 and its cause goes into the operation's wire record, as never sent (the guard
    refused it, no connection) or as lost (the connection failed after it went out). Raised, it
    would escape the SDK's request task and end the whole session, every other call on it
    included: a legacy server's call that outlives its timeout still hits the read timeout later.

    A failure while a response body is read happens after this returns, and still ends the
    session; the client reports that as a lost connection."""

    async def handle_async_request(self, request: "httpx2.Request") -> "httpx2.Response":
        try:
            return await super().handle_async_request(request)
        except _NOT_SENT as e:
            wire.record_unsent(e)
        except httpx2.TransportError as e:
            wire.record_lost(e)
        return httpx2.Response(_STAND_IN_STATUS, request=request)


class PerOriginGuardedTransport(httpx.AsyncBaseTransport):
    """For OAuth discovery, which legitimately crosses origins (a server's metadata names
    its authorization server): every origin is checked and pinned by its own guard, under
    `policy` for that origin's host."""

    def __init__(self, policy: MCPUrlPolicy, *, inner: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self._policy = policy
        self._inner = inner
        self._by_origin: dict[tuple[str, str, Optional[int]], GuardedTransport] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        origin = _origin(request.url)
        transport = self._by_origin.get(origin)
        if transport is None:
            url = str(request.url)
            transport = self._by_origin[origin] = GuardedTransport(
                url, allow_private=self._policy.private_ok(url), inner=self._inner,
            )
        return await transport.handle_async_request(request)

    async def aclose(self) -> None:
        for transport in self._by_origin.values():
            await transport.aclose()


def guarded_mcp_http_client(
    base_url: str,
    *,
    allow_private: bool,
    headers: Optional[dict[str, str]] = None,
    auth: "Optional[httpx2.Auth]" = None,
    timeout: "Optional[httpx2.Timeout]" = None,
    read_timeout: Optional[float] = None,
    inner: "Optional[httpx2.AsyncBaseTransport]" = None,
) -> "httpx2.AsyncClient":
    """The httpx2 client MCP traffic goes through: the guard, the MCP SDK's own default
    timeouts (30 s, with `read_timeout` or 300 s for reads; httpx2's own default is 5 s), no
    environment settings, and every response noted in the operation's wire record."""
    return httpx2.AsyncClient(
        timeout=timeout or httpx2.Timeout(MCP_DEFAULT_TIMEOUT, read=read_timeout or MCP_DEFAULT_SSE_READ_TIMEOUT),
        headers=headers,
        auth=auth,
        trust_env=False,
        transport=McpGuardedTransport(base_url, allow_private=allow_private, inner=inner),
        event_hooks={"response": [wire.record_response]},
    )


def guarded_mcp_http_client_factory(
    base_url: str,
    *,
    allow_private: bool,
    read_timeout: Optional[float] = None,
    inner: "Optional[httpx2.AsyncBaseTransport]" = None,
) -> "Callable[..., httpx2.AsyncClient]":
    """`guarded_mcp_http_client` as the `httpx_client_factory` the SDK's SSE transport asks for."""

    def _factory(
        headers: Optional[dict[str, str]] = None,
        timeout: "Optional[httpx2.Timeout]" = None,
        auth: "Optional[httpx2.Auth]" = None,
        **_: Any,  # noqa: ANN401
    ) -> "httpx2.AsyncClient":
        return guarded_mcp_http_client(
            base_url, allow_private=allow_private, headers=headers, auth=auth, timeout=timeout,
            read_timeout=read_timeout, inner=inner,
        )

    return _factory

