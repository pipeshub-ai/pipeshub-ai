"""Keeps the Web and RSS connectors' requests off loopback, private, link-local and cloud
metadata addresses, redirects included, using the blocked-address policy in ``app.utils.url_fetcher``.
Each check resolves the host once and the request is sent to that answer, so a second DNS answer
(rebinding) can't move it somewhere the check never saw.

Operators list internal hosts the connectors may crawl in ``WEB_CONNECTOR_ALLOWED_HOSTS``
(comma-separated host names). Link-local and cloud metadata addresses stay blocked for them.

With ``PIPESHUB_WEB_FETCH_VIA_PROXY`` on (``app.utils.web_fetch_proxy``), sessions made with
``via_proxy=True`` and the browser's guard proxy send requests through the deployment's proxy.
The address check still refuses what it can see here; a name that does not resolve here is left
to the proxy.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import ipaddress
import os
import socket
import ssl
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.helpers import strip_auth_from_url
from aiohttp.resolver import DefaultResolver
from yarl import URL

from app.agents.mcp.url_guard import PROXY_ALLOWED_HOSTS_ENV, proxy_sends_name
from app.sources.client.http.address_guard import (
    AddressNotAllowedError,
    check_url_allowed,
)
from app.utils.http_client_events import aiohttp_tracing
from app.utils.outbound_proxy import managed
from app.utils.url_fetcher import (
    FetchError,
    IPAddress,
    PublicTarget,
    _hostname_is_blocked,
    _ip_is_blocked,
    announce_refused,
    is_never_allowed_address,
    private_addresses_blocked,
    resolve_public_http_target,
)
from app.utils.web_fetch_proxy import (
    WebFetchProxy,
    env_proxy_hosts,
    proxy_ca_file,
    proxy_hosts,
    web_fetch_proxy,
    web_fetch_via_proxy_enabled,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from aiohttp import ClientHandlerType, ClientRequest, ClientResponse


ALLOWED_HOSTS_ENV = "WEB_CONNECTOR_ALLOWED_HOSTS"
_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass
class Reached:
    """Where the guarded requests made inside ``addresses_reached`` went, every redirect included."""

    # As the URL named them.
    hosts: set[str] = field(default_factory=set)
    # Or may have gone: every address a host resolved to at the lookup its connection used.
    addresses: set[str] = field(default_factory=set)


_reached: ContextVar[Reached | None] = ContextVar("web_addresses_reached", default=None)
# Whether the request being sent goes to its own host, not through a proxy (``_send``).
_sent_directly: ContextVar[bool] = ContextVar("web_request_sent_directly", default=False)


@contextlib.contextmanager
def addresses_reached() -> Iterator[Reached]:
    """The hosts and addresses the guarded requests made inside were sent to (``Reached``)."""
    seen = Reached()
    token = _reached.set(seen)
    try:
        yield seen
    finally:
        _reached.reset(token)


def _note_reached(addresses: Iterable[object] = (), *, host: str | None = None) -> None:
    seen = _reached.get()
    if seen is not None:
        seen.addresses.update(str(address) for address in addresses)
        if host:
            seen.hosts.add(host)


class UnsafeAddressError(aiohttp.ClientConnectionError):
    """The URL isn't http(s), or its host is or resolves to an address the connectors may not reach."""


@functools.cache
def _allowed_hosts() -> frozenset[str]:
    return frozenset(
        host.strip().lower().removesuffix(".") for host in os.getenv(ALLOWED_HOSTS_ENV, "").split(",") if host.strip()
    )


def _host_allowed(host: str | None) -> bool:
    return bool(host) and host.lower().removesuffix(".") in _allowed_hosts()


def is_allowed_host(host: str | None) -> bool:
    """Whether WEB_CONNECTOR_ALLOWED_HOSTS lists ``host``: an internal host an admin opened to
    the connectors, held to link-local and cloud metadata only."""
    return _host_allowed(host)


def _refuse_never_allowed(host: str, ip: IPAddress) -> None:
    if is_never_allowed_address(ip):
        announce_refused(ip)
        raise UnsafeAddressError(f"{host!r} resolves to a link-local or cloud metadata address")


def _resolve_allowed_host(url: str) -> PublicTarget:
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or _DEFAULT_PORTS[parts.scheme]
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = tuple(dict.fromkeys(ipaddress.ip_address(info[4][0]) for info in infos))
    for ip in addresses:
        _refuse_never_allowed(host, ip)
    return PublicTarget(parts.scheme, host, port, addresses)


async def resolve_target(url: str, *, operator_hosts: bool = True) -> PublicTarget | None:
    """The checked address to send a request for ``url`` to; None when its host doesn't resolve.
    ``operator_hosts=False`` (a personal connector) ignores ``WEB_CONNECTOR_ALLOWED_HOSTS``.

    Raises:
        UnsafeAddressError: if the URL can't be fetched or any address it resolves to is blocked.
    """
    target = await _checked_target(url, operator_hosts=operator_hosts)
    _note_reached(target.addresses if target is not None else (), host=urlsplit(url).hostname)
    return target


async def _checked_target(url: str, *, operator_hosts: bool) -> PublicTarget | None:
    try:
        parts = urlsplit(url)
        allowed = operator_hosts and parts.scheme in _DEFAULT_PORTS and _host_allowed(parts.hostname)
    except ValueError as e:
        raise UnsafeAddressError(f"{url!r} is not a valid URL") from e
    if allowed:
        try:
            return await asyncio.to_thread(_resolve_allowed_host, url)
        except socket.gaierror:
            return None
        except ValueError as e:
            raise UnsafeAddressError(f"{url!r} has an invalid port or address") from e
    try:
        return await asyncio.to_thread(resolve_public_http_target, url)
    except FetchError as e:
        if isinstance(e.__cause__, socket.gaierror):
            return None
        raise UnsafeAddressError(str(e)) from e


def check_proxied_target(url: str, *, operator_hosts: bool = True) -> None:
    """``resolve_target``'s check for a request sent through the deployment's proxy, for code
    that runs off the event loop. A host that doesn't resolve here passes: the proxy resolves it.

    Raises:
        UnsafeAddressError: if the URL can't be fetched or any address it resolves to here is blocked.
    """
    try:
        parts = urlsplit(url)
        if operator_hosts and parts.scheme in _DEFAULT_PORTS and _host_allowed(parts.hostname):
            _resolve_allowed_host(url)
        else:
            resolve_public_http_target(url)
    except socket.gaierror:
        return
    except FetchError as e:
        if isinstance(e.__cause__, socket.gaierror):
            return
        raise UnsafeAddressError(str(e)) from e
    except ValueError as e:
        raise UnsafeAddressError(f"{url!r} has an invalid port or address") from e


async def is_unsafe_url(url: str, *, operator_hosts: bool = True) -> bool:
    """Whether ``url`` must not be requested; a host that doesn't resolve is left to the fetch to fail."""
    try:
        await resolve_target(url, operator_hosts=operator_hosts)
    except UnsafeAddressError:
        return True
    return False


def _check(host: str, address: str, *, allow_private: bool = False, allowed_hosts: bool = True) -> None:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError as e:
        raise UnsafeAddressError(f"{host!r} resolves to an unusable address") from e
    if allowed_hosts and _host_allowed(host):
        _refuse_never_allowed(host, ip)
        return
    if allow_private:
        if _hostname_is_blocked(host, allow_private=True) or _ip_is_blocked(ip, allow_private=True):
            announce_refused(ip)
            raise UnsafeAddressError(f"{host!r} is this server, a link-local or a cloud metadata address")
        return
    if _hostname_is_blocked(host) or _ip_is_blocked(ip):
        announce_refused(ip)
        raise UnsafeAddressError(f"{host!r} is not a public address")


class GuardedResolver(AbstractResolver):
    """aiohttp resolver that refuses a host resolving to a blocked address. The connection is made
    to the addresses returned here, so the check and the connect see the same answer."""

    def __init__(
        self, *, allow_private: bool = False, allowed_hosts: bool = True, proxy_hosts: frozenset[str] = frozenset(),
    ) -> None:
        self._resolver = DefaultResolver()
        self._allow_private = allow_private
        self._allowed_hosts = allowed_hosts
        # The deployment's own proxy: operator configuration, often on a private address. Trusted only as
        # the proxy of a request: a URL can name that host too, with no proxy applying to it (``NO_PROXY``).
        # The connector must not cache lookups then (``use_dns_cache=False``): one request would get the
        # answer that was accepted for the other kind.
        self._proxy_hosts = proxy_hosts

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET) -> list[ResolveResult]:
        results = await self._resolver.resolve(host, port, family)
        if host.lower().removesuffix(".") in self._proxy_hosts and not _sent_directly.get():
            return results
        for result in results:
            _check(host, result["host"], allow_private=self._allow_private, allowed_hosts=self._allowed_hosts)
        _note_reached(result["host"] for result in results)
        return results

    async def close(self) -> None:
        await self._resolver.close()


async def _check_resolved_here(host: str, port: int | None, *, allow_private: bool, allowed_hosts: bool) -> None:
    """Check the addresses ``host`` resolves to here. A request sent through a proxy never asks
    the session's resolver about its host, so its middleware asks here instead; a host that
    doesn't resolve here is left to the proxy."""
    if not (allowed_hosts and _host_allowed(host)) and _hostname_is_blocked(host, allow_private=allow_private):
        announce_refused(host)
        raise UnsafeAddressError(f"{host!r} is not a public address")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return
    for info in infos:
        _check(host, str(info[4][0]), allow_private=allow_private, allowed_hosts=allowed_hosts)


def _route_through_proxy(request: ClientRequest, proxy: WebFetchProxy) -> None:
    """Send ``request`` through ``proxy``. Set on each request rather than left to aiohttp's
    ``trust_env``, which ignores ``ALL_PROXY`` and drops ``https://`` proxy URLs, so every fetch
    path takes the proxy ``web_fetch_proxy`` chose (``NO_PROXY`` included). An ``https://`` proxy
    is verified with the session's CA context, as the sites are."""
    proxy_url, proxy_auth = strip_auth_from_url(URL(proxy.url))
    request.update_proxy(proxy_url, proxy_auth, None)


async def _send(request: ClientRequest, handler: ClientHandlerType) -> ClientResponse:
    """Send ``request``, telling ``GuardedResolver`` whether the host it looks up is a proxy or the site."""
    token = _sent_directly.set(request.proxy is None)
    try:
        return await handler(request)
    finally:
        _sent_directly.reset(token)


async def _guard_request(
    request: ClientRequest,
    handler: ClientHandlerType,
    *,
    allow_private: bool = False,
    public_https_only: bool = False,
    via_proxy: bool = False,
    https_only: bool = False,
    operator_hosts: bool = True,
) -> ClientResponse:
    """Runs for every request the session sends, redirects included. aiohttp connects to an IP
    literal without asking the resolver, so literals are checked here. With ``via_proxy``, each
    request is also given the proxy ``web_fetch_proxy`` picks for its URL, if any."""
    parts = urlsplit(str(request.url))
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UnsafeAddressError(f"Only http and https URLs can be fetched, not {parts.scheme!r}")
    if (public_https_only or https_only) and parts.scheme != "https":
        # A 307 keeps the POST body, which can carry the client secret and a code or token.
        raise UnsafeAddressError(f"Only https URLs can be fetched here, not {parts.scheme!r}")
    _note_reached(host=parts.hostname)
    proxy = web_fetch_proxy(str(request.url)) if via_proxy else None
    try:
        ipaddress.ip_address(parts.hostname)
    except ValueError:
        if proxy is not None:
            # The proxy resolves the name, so the session's resolver never sees it: check it here.
            await _check_resolved_here(
                parts.hostname, parts.port, allow_private=allow_private,
                allowed_hosts=operator_hosts and not public_https_only,
            )
            _route_through_proxy(request, proxy)
        return await _send(request, handler)
    _check(
        parts.hostname,
        parts.hostname,
        allow_private=allow_private,
        allowed_hosts=operator_hosts and not public_https_only,
    )
    _note_reached([parts.hostname])
    if proxy is not None:
        _route_through_proxy(request, proxy)
    return await _send(request, handler)


def _check_listed_hop(url: str, host: str) -> None:
    """A WEB_CONNECTOR_ALLOWED_HOSTS host about to go to the proxy. Unlike ``check_proxied_target``,
    a host that doesn't resolve here is refused unless the proxy may resolve it: unresolved, it could
    be a cloud metadata address."""
    try:
        _resolve_allowed_host(url)
    except socket.gaierror as e:
        if not proxy_sends_name(host):
            raise UnsafeAddressError(
                f"{host!r} can't be looked up on this server. To let the proxy look it up, add it to "
                f"{PROXY_ALLOWED_HOSTS_ENV}."
            ) from e
    except ValueError as e:
        raise UnsafeAddressError(f"{url!r} has an invalid port or address") from e


async def _check_proxied_hop(
    request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType, *, public_only: bool,
    operator_hosts: bool, guard: aiohttp.ClientMiddlewareType,
) -> aiohttp.ClientResponse:
    """A request sent through HTTP(S)_PROXY names its host to the proxy, so the session's resolver
    never sees it: check that host here, by the endpoint's own rule, on every hop, redirects included.
    A hop sent directly to a proxy host (``NO_PROXY``) is checked too, by the same rule.

    shortcut: the proxy looks the name up again (not pinned), as ``check_url_allowed`` says.
    """
    host = (request.url.host or "").lower().removesuffix(".")
    if request.proxy is not None or host in env_proxy_hosts():
        try:
            # Only under a PIPESHUB_* proxy: standard variables alone keep the rule they had.
            if operator_hosts and is_allowed_host(host) and managed(os.environ):
                await asyncio.to_thread(_check_listed_hop, str(request.url), host)
            else:
                await asyncio.to_thread(
                    check_url_allowed, str(request.url), allow_private=False if public_only else None,
                )
        except AddressNotAllowedError as e:
            raise UnsafeAddressError(str(e)) from e
    return await guard(request, handler)


def guarded_session_kwargs(
    *,
    allow_private: bool = False,
    public_https_only: bool = False,
    via_proxy: bool = False,
    https_only: bool = False,
    operator_hosts: bool = True,
    trusted_proxy_hosts: frozenset[str] = frozenset(),
    operator_proxy: bool = False,
) -> dict[str, object]:
    """The ``aiohttp.ClientSession`` arguments that keep its requests, and the redirects it
    follows, on public addresses.

    ``allow_private`` relaxes that to the deployment's rule for hosts users type (see
    ``app.utils.url_fetcher.private_addresses_blocked``): the deployment's network is allowed,
    this server, link-local and cloud metadata addresses never.

    ``public_https_only`` is for addresses a person typed for their own use: every request,
    redirects included, must be https to a public address, and ``WEB_CONNECTOR_ALLOWED_HOSTS``
    (internal hosts an admin opened to the Web connector) does not apply. It overrides
    ``allow_private``.

    ``via_proxy`` is for untrusted web fetches: with ``PIPESHUB_WEB_FETCH_VIA_PROXY`` on, each
    request, every redirect included, goes through the proxy ``web_fetch_proxy`` picks for its
    URL (``NO_PROXY`` honoured), and sites and an ``https://`` proxy are verified against the
    proxy CA bundle. ``trust_env`` stays off, so aiohttp never picks a proxy of its own.

    ``https_only`` holds every request, redirects included, to https and leaves the address rule
    as it is: for a session whose requests carry a secret, such as an OAuth client's.

    ``operator_hosts=False`` ignores ``WEB_CONNECTOR_ALLOWED_HOSTS`` without also requiring https:
    for a client that serves a personal connector, which reaches public addresses only.

    ``trusted_proxy_hosts`` are hosts the resolver accepts as a request's proxy, for a session whose own
    proxy settings send it through them; the hosts sent through the proxy are the caller's to check.

    ``operator_proxy`` sends the requests through the deployment's ``PIPESHUB_*`` proxy (``NO_PROXY``
    honoured), for endpoints an admin configured. Each proxied hop is checked by name, not pinned.
    """
    allow_private = allow_private and not public_https_only
    use_operator_hosts = operator_hosts and not public_https_only
    proxied = via_proxy and web_fetch_via_proxy_enabled()
    connector_kwargs: dict[str, object] = {}
    if proxied:
        ca_file = proxy_ca_file()
        if ca_file:
            connector_kwargs["ssl"] = ssl.create_default_context(cafile=ca_file)
    # Without a PIPESHUB_* proxy these sessions connect directly, standard variables or not.
    operator_proxy = operator_proxy and managed(os.environ)
    if operator_proxy:
        trusted_proxy_hosts |= env_proxy_hosts()
    trusted_proxy_hosts |= proxy_hosts() if proxied else frozenset()
    if trusted_proxy_hosts:
        connector_kwargs["use_dns_cache"] = False
    kwargs: dict[str, object] = {
        "connector": aiohttp.TCPConnector(
            resolver=GuardedResolver(
                allow_private=allow_private,
                allowed_hosts=use_operator_hosts,
                proxy_hosts=trusted_proxy_hosts,
            ),
            **connector_kwargs,  # type: ignore[arg-type]
        ),
        "middlewares": (
            functools.partial(
                _guard_request,
                allow_private=allow_private,
                public_https_only=public_https_only,
                via_proxy=proxied,
                https_only=https_only,
                operator_hosts=operator_hosts,
            ),
        ),
    }
    if operator_proxy:
        kwargs["trust_env"] = True
        # A caller that asks for public addresses while the deployment allows private ones keeps its rule.
        public_only = public_https_only or not operator_hosts or not (allow_private or private_addresses_blocked())
        kwargs["middlewares"] = tuple(
            functools.partial(
                _check_proxied_hop, public_only=public_only, operator_hosts=use_operator_hosts, guard=guard,
            )
            for guard in kwargs["middlewares"]  # type: ignore[attr-defined]
        )
    return kwargs


def create_guarded_session(
    *, allow_private: bool = False, via_proxy: bool = False, operator_hosts: bool = True,
    operator_proxy: bool = False, **kwargs: object,
) -> aiohttp.ClientSession:
    """An aiohttp session built with ``guarded_session_kwargs``."""
    return aiohttp.ClientSession(
        **aiohttp_tracing("public_web"),
        **guarded_session_kwargs(
            allow_private=allow_private, via_proxy=via_proxy, operator_hosts=operator_hosts,
            operator_proxy=operator_proxy,
        ),
        **kwargs,  # type: ignore[arg-type]
    )


_PROXY_HEAD_LIMIT = 64 * 1024
_PROXY_CONNECT_TIMEOUT = 15
_PROXY_REFUSED = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()


def _origin_form(
    method: str, target: str, version: str, header_lines: list[bytes], upstream: WebFetchProxy | None = None,
) -> bytes:
    """A proxied plain-http request as the origin server expects it, or, with ``upstream``, as
    that proxy expects it (the full URL, and its credentials). Unless it's an upgrade
    (WebSocket), the connection closes after one answer, so Chromium can't reuse it for another
    host that this connection was never checked for."""
    parts = urlsplit(target)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    upgrade = any(line.lower().startswith(b"upgrade:") for line in header_lines)
    kept = [
        line for line in header_lines
        if (upgrade or not line.lower().startswith((b"connection:", b"proxy-connection:", b"keep-alive:")))
        and not (upstream is not None and line.lower().startswith(b"proxy-authorization:"))
    ]
    if not upgrade:
        kept.append(b"Connection: close")
    if upstream is not None:
        path = target
        kept.extend(_proxy_auth_lines(upstream))
    return f"{method} {path} {version}\r\n".encode("latin-1") + b"".join(line + b"\r\n" for line in kept) + b"\r\n"


def _proxy_auth_lines(upstream: WebFetchProxy) -> list[bytes]:
    parts = urlsplit(upstream.url)
    if parts.username is None:
        return []
    credentials = f"{unquote(parts.username)}:{unquote(parts.password or '')}".encode()
    return [b"Proxy-Authorization: Basic " + base64.b64encode(credentials)]


async def _connect_upstream(upstream: WebFetchProxy) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """A connection to the deployment's proxy. Only a plain-http proxy URL is supported here."""
    parts = urlsplit(upstream.url)
    if parts.scheme != "http" or not parts.hostname:
        raise ValueError(f"The browser can only chain to an http:// proxy, not {parts.scheme!r}")
    async with asyncio.timeout(_PROXY_CONNECT_TIMEOUT):
        return await asyncio.open_connection(parts.hostname, parts.port or 80, limit=_PROXY_HEAD_LIMIT)


async def _tunnel_upstream(
    upstream: WebFetchProxy, target: str,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """A CONNECT tunnel to ``target`` (``host:port``) through the deployment's proxy."""
    reader, writer = await _connect_upstream(upstream)
    try:
        request = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n".encode("latin-1")
        request += b"".join(line + b"\r\n" for line in _proxy_auth_lines(upstream)) + b"\r\n"
        writer.write(request)
        await writer.drain()
        async with asyncio.timeout(_PROXY_CONNECT_TIMEOUT):
            head = await reader.readuntil(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0].split(b" ", 2)
        if len(status) < 2 or status[1] != b"200":
            raise OSError(f"The proxy refused the tunnel to {target!r}")
    except BaseException:
        writer.close()
        raise
    return reader, writer


async def _connect_checked(pin: PublicTarget) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to the first reachable address of ``pin``; every one of them passed the check.
    All attempts share one deadline."""
    connection: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
    try:
        async with asyncio.timeout(_PROXY_CONNECT_TIMEOUT):
            for address in pin.addresses[:-1]:
                with contextlib.suppress(OSError):
                    connection = await asyncio.open_connection(str(address), pin.port)
                    return connection  # noqa: RET504 -- held so the except block can close it
            connection = await asyncio.open_connection(str(pin.addresses[-1]), pin.port)
            return connection  # noqa: RET504 -- held so the except block can close it
    except BaseException:
        # The deadline or a cancel can land just after the connect; don't leave that socket open.
        if connection is not None:
            connection[1].close()
        raise


async def _serve_proxy_client(
    client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter, *, operator_hosts: bool = True,
) -> None:
    try:
        head = await asyncio.wait_for(client_reader.readuntil(b"\r\n\r\n"), timeout=30)
        request_line, *header_lines = head[:-4].split(b"\r\n")
        method, target, version = request_line.decode("latin-1").split(" ", 2)
        url = f"https://{target}/" if method == "CONNECT" else target
        upstream = web_fetch_proxy(url)
        if upstream is not None:
            await asyncio.to_thread(check_proxied_target, url, operator_hosts=operator_hosts)
            if method == "CONNECT":
                upstream_reader, upstream_writer = await _tunnel_upstream(upstream, target)
            else:
                upstream_reader, upstream_writer = await _connect_upstream(upstream)
        else:
            pin = await resolve_target(url, operator_hosts=operator_hosts)
            if pin is None:
                raise UnsafeAddressError(f"{url!r} did not resolve")
            upstream_reader, upstream_writer = await _connect_checked(pin)
    except (UnsafeAddressError, ValueError, OSError, asyncio.TimeoutError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
        with contextlib.suppress(ConnectionError, OSError):
            client_writer.write(_PROXY_REFUSED)
            await client_writer.drain()
        client_writer.close()
        return
    if method == "CONNECT":
        client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    else:
        upstream_writer.write(_origin_form(method, target, version, header_lines, upstream))
    await asyncio.gather(_pipe(client_reader, upstream_writer), _pipe(upstream_reader, client_writer))


async def start_guard_proxy(*, operator_hosts: bool = True) -> asyncio.Server:
    """An HTTP proxy on loopback for the headless browser. Chromium sends every request through it,
    redirect hops, subresources and WebSockets included, and it connects only to an address that
    passed the check, so the browser can't reach an internal address or be moved by a second DNS answer.
    ``operator_hosts=False`` (pages a personal connector loads) ignores ``WEB_CONNECTOR_ALLOWED_HOSTS``."""
    return await asyncio.start_server(
        functools.partial(_serve_proxy_client, operator_hosts=operator_hosts), "127.0.0.1", 0, limit=_PROXY_HEAD_LIMIT,
    )
