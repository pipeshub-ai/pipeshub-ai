"""
Robust & fast URL fetcher with multi-strategy fallback.

Fallback chain:
  1. curl_cffi with browser impersonation (rotates profiles)
  2. curl_cffi with HTTP/1.1 forced (some sites reject HTTP/2 fingerprints)
  3. cloudscraper (JS challenge solver, if installed)
  4. Plain requests with stealth headers (last resort)

Install:
  pip install curl_cffi
  pip install cloudscraper requests   # optional fallbacks
"""

import asyncio
import ipaddress
import os
import random
import re
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Literal, override
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit

from app import platform_events
from app.utils.logger import create_logger
from app.utils.web_fetch_proxy import WebFetchProxy, web_fetch_proxy

if TYPE_CHECKING:
    from curl_cffi import CurlOpt
    from requests import PreparedRequest

    # requests' stubs name the return type of the method it documents for overriding only privately.
    from requests.adapters import (
        HTTPAdapter,
        _HostParams,  # pyright: ignore[reportPrivateUsage]
        _PoolKwargs,  # pyright: ignore[reportPrivateUsage]
    )

logger = create_logger(__name__)

# ---------------------------------------------------------------------------
# HTTP status constants
# ---------------------------------------------------------------------------
HTTP_STATUS_OK = 200
HTTP_STATUS_MULTIPLE_CHOICES = 300
HTTP_STATUS_BAD_REQUEST = 400
HTTP_STATUS_FORBIDDEN = 403
HTTP_STATUS_CLIENT_ERROR_MAX = 500


# ---------------------------------------------------------------------------
# Response wrapper (unified across all strategies)
# ---------------------------------------------------------------------------

@dataclass
class FetchResult:
    status_code: int
    text: str
    content: bytes
    headers: dict
    url: str
    strategy: str  # which strategy succeeded




class FetchError(Exception):
    def __init__(self, message: str, status_code: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code


class BlockedAddressError(FetchError):
    """The URL names, or resolves to, an address or host name the policy refuses."""


class UnresolvableHostError(FetchError):
    """The hostname has no addresses here — as opposed to addresses that are not allowed."""


# The harness's name for the same error (MCP hub, MCP client and OAuth discovery catch it).
UnresolvedHostError = UnresolvableHostError


# Hostnames that must never be fetched (SSRF / metadata endpoints).
_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "metadata.google.internal",
    }
)


# RFC 6052 NAT64 "Well-Known Prefix" — DNS64 resolvers synthesize addresses in this range to
# carry real IPv4 destinations over IPv6-only networks (common on NAT64/DNS64 VPNs and carrier
# networks). Python's `IPv6Address.is_reserved` flags the entire `::/8` superblock — which
# contains this prefix — as reserved, which would otherwise block every public IPv4-only host
# resolved from such a network.
_NAT64_WELL_KNOWN_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")


_DEFAULT_PORTS = {"http": 80, "https": 443}

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class PublicTarget:
    """A validated http(s) URL target: every address in ``addresses`` passed the SSRF policy."""

    scheme: str
    host: str
    port: int
    addresses: tuple[IPAddress, ...]

    @property
    def pinned_address(self) -> IPAddress:
        """The validated address every transport connects to for this hop."""
        return self.addresses[0]


# Cloud metadata / platform endpoints that no range rule catches: Alibaba Cloud's metadata
# service sits in CGNAT space (allowed when block_non_global is False) and Azure's WireServer
# uses a public address. Link-local metadata (169.254.169.254, ...) and AWS's IPv6 IMDS
# (fd00:ec2::254) are already covered by is_link_local / is_private. IPv6 forms that carry one
# of these (::ffff:168.63.129.16, ...) are caught by unwrapping them first — see
# `_ip_is_blocked`.
_CLOUD_METADATA_ADDRESSES = frozenset(
    {
        ipaddress.ip_address("100.100.100.200"),
        ipaddress.ip_address("168.63.129.16"),
        # AWS's IPv6 IMDS is private (ULA), so only `allow_private` callers need it listed.
        ipaddress.ip_address("fd00:ec2::254"),
    }
)


def _ip_is_blocked(ip: IPAddress, *, block_non_global: bool = True, allow_private: bool = False) -> bool:
    """True if the address must not be contacted by the generic HTTP fetcher.

    IPv6 addresses that carry an IPv4 address are judged by it, since the metadata list and
    the IPv4 rules would otherwise never see it:

    - IPv4-mapped (``::ffff:a.b.c.d``) and NAT64 well-known-prefix addresses reach that IPv4
      host itself (a dual-stack socket, a NAT64 gateway), so its verdict is the verdict — a
      mapped or NAT64-routed public host stays reachable, a metadata one does not.
    - 6to4 and Teredo addresses go through relays but carry caller-chosen IPv4 bits, so they
      are blocked when either the address itself or an embedded IPv4 address is.

    ``block_non_global`` also rejects addresses that are not globally routable but are not
    flagged private either, e.g. CGNAT ``100.64.0.0/10``. Known cloud metadata addresses are
    rejected regardless of it.

    ``allow_private`` is for admin-configured targets that may legitimately sit on the
    deployment's own network (RFC1918, ULA, CGNAT). Loopback, link-local, metadata,
    multicast, reserved and unspecified addresses stay blocked.
    """
    if _has_zone(ip):
        return True
    return any(
        _is_refused(judged, block_non_global=block_non_global, allow_private=allow_private) for judged in _judged_by(ip)
    )


def _is_refused(ip: IPAddress, *, block_non_global: bool, allow_private: bool) -> bool:
    """The policy of ``_ip_is_blocked`` for one address, whatever it carries."""
    if ip in _CLOUD_METADATA_ADDRESSES:
        return True
    if allow_private:
        return bool(ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified)
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        # Deprecated IPv6 site-local (fec0::/10): Python calls it global, but it is a site's own network.
        or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)
        or (block_non_global and not ip.is_global)
    )


PRIVATE_ADDRESS_SWITCH_ENV = "PIPESHUB_BLOCK_PRIVATE_ADDRESSES"
SWITCH_ON_VALUES = frozenset({"true", "1", "yes", "on"})
SWITCH_OFF_VALUES = frozenset({"false", "0", "no", "off"})


def private_addresses_blocked() -> bool:
    """Whether endpoints an admin configures (AI model servers) must be public addresses.

    Off by default: a self-hosted install normally runs its models on localhost or a
    private network. A deployment shared by organisations that don't trust each other
    turns it on.
    """
    return os.getenv(PRIVATE_ADDRESS_SWITCH_ENV, "").strip().lower() in SWITCH_ON_VALUES


def literal_ip(host: str) -> IPAddress | None:
    """``host`` as an address when it is one, without a DNS lookup. Includes the legacy IPv4
    spellings the socket layer accepts (``2852039166``, ``0xA9FEA9FE``, ``169.254.43518``).
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.ip_address(socket.inet_aton(host))
    except (OSError, UnicodeError, ValueError):  # ValueError: an embedded NUL
        return None


def _has_zone(ip: IPAddress) -> bool:
    """An IPv6 address with a zone (``fd00:ec2::254%eth0``). A zone only means something on a
    link-local address, and the zoned form compares unequal to the plain one, so the metadata
    list would never match it."""
    return isinstance(ip, ipaddress.IPv6Address) and ip.scope_id is not None


def is_never_allowed_address(ip: IPAddress) -> bool:
    """Link-local, unspecified and cloud metadata addresses, and any IPv6 address with a zone:
    nothing a user or admin configures may reach them, whatever else a deployment allows."""
    if _has_zone(ip):
        return True
    ip = _unwrapped(ip)
    # 0.0.0.0 and :: name no host; the kernel dials them as "this machine", whatever listens there.
    return ip.is_link_local or ip.is_unspecified or ip in _CLOUD_METADATA_ADDRESSES


def _unwrapped(ip: IPAddress) -> IPAddress:
    """The IPv4 address an IPv4-mapped or NAT64 address carries, else ``ip``."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return ip.ipv4_mapped
        if ip in _NAT64_WELL_KNOWN_PREFIX:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def _judged_by(ip: IPAddress) -> list[IPAddress]:
    """The addresses whose verdict is the verdict on ``ip``: the IPv4 address an IPv4-mapped or NAT64 one carries, or
    ``ip`` itself and the IPv4 addresses a 6to4 or Teredo one carries."""
    ip = _unwrapped(ip)
    if not isinstance(ip, ipaddress.IPv6Address):
        return [ip]
    return [ip, ip.sixtofour] if ip.sixtofour is not None else [ip, *(ip.teredo or ())]


def _refused_kind(ip: IPAddress) -> str:
    if _has_zone(ip):
        ip = ipaddress.IPv6Address(int(ip))  # a zone is refused on any address; the kind is that of the address in it
    if ip.is_loopback or ip.is_unspecified:
        return "loopback"
    return "metadata" if is_never_allowed_address(ip) else "private"


def announce_refused(target: IPAddress | str) -> None:
    """Announce that a refused address or host name was asked for. Call it where the refusal is
    raised, not where an address is only classified. The address itself is never in the payload."""
    if isinstance(target, str):
        name = target.lower().removesuffix(".")
        if name == "metadata.google.internal":
            kind = "metadata"
        else:
            kind = "loopback" if name == "localhost" or name.endswith(".localhost") else "private"
    else:
        kinds = {_refused_kind(judged) for judged in _judged_by(target)}
        kind = next(kind for kind in ("metadata", "loopback", "private") if kind in kinds)
    platform_events.emit("outbound_address.refused", kind=kind)


def _hostname_is_blocked(hostname: str, *, allow_private: bool = False) -> bool:
    hn = hostname.lower().removesuffix(".")
    if hn in _BLOCKED_HOSTNAMES:
        return True
    if hn.endswith(".localhost"):
        return True
    # mDNS names are LAN hosts: private, not loopback.
    return hn.endswith(".local") and not allow_private


def _check_static(
    url: str,
    *,
    refuses_address: Callable[[IPAddress], bool],
    refuses_hostname: Callable[[str], bool],
) -> tuple[str, str, int, IPAddress | None]:
    """Everything the policy can decide without DNS: scheme, hostname blocklist, port
    and a literal IP. Returns ``(scheme, hostname, port, literal_ip_or_None)``."""
    parsed = urlparse(url)
    if parsed.scheme not in _DEFAULT_PORTS:
        raise FetchError(f"Only HTTP/HTTPS URLs are allowed, got scheme {parsed.scheme!r}")

    hostname = parsed.hostname
    if not hostname:
        raise FetchError("URL has no hostname")

    try:
        port = parsed.port or _DEFAULT_PORTS[parsed.scheme]
    except ValueError as e:
        raise FetchError("URL has an invalid port") from e

    if refuses_hostname(hostname):
        announce_refused(hostname)
        raise BlockedAddressError(f"Blocked unsafe URL hostname: {hostname}")

    # The legacy spellings too (2852039166 is 169.254.169.254): the resolver reads them as
    # addresses, so a check that only knows dotted quads would pass them where nothing resolves (save time).
    address = literal_ip(hostname)
    if address is not None and refuses_address(address):
        announce_refused(address)
        raise BlockedAddressError(f"Blocked unsafe URL address: {address}")
    return parsed.scheme, hostname, port, address


def _public_rule(
    *, block_non_global: bool, allow_private: bool,
) -> dict[str, Callable[..., bool]]:
    return {
        "refuses_address": partial(_ip_is_blocked, block_non_global=block_non_global, allow_private=allow_private),
        "refuses_hostname": partial(_hostname_is_blocked, allow_private=allow_private),
    }


def check_http_url_without_resolving(
    url: str, *, block_non_global: bool = True, allow_private: bool = False,
) -> None:
    """The DNS-free part of the policy, for validating a URL at save time. A connection
    must still go through ``resolve_public_http_target``.

    Raises:
        FetchError: if the URL's scheme/hostname/port/literal address is disallowed.
    """
    _check_static(url, **_public_rule(block_non_global=block_non_global, allow_private=allow_private))


def resolve_public_http_target(
    url: str, *, block_non_global: bool = True, allow_private: bool = False,
) -> PublicTarget:
    """Resolve ``url`` and reject it if it could reach loopback, RFC1918, link-local,
    cloud metadata or other non-public addresses. Every resolved address must pass,
    so one private A record among public ones is enough to reject the URL.

    This is the single blocked-host policy: ``validate_public_http_url``, ``fetch_url``
    (per redirect hop) and ``app.utils.public_http`` all go through it.

    Raises:
        FetchError: if the URL's scheme/hostname/port/resolved address is disallowed.
    """
    return resolve_http_target(url, **_public_rule(block_non_global=block_non_global, allow_private=allow_private))


def resolve_http_target(
    url: str,
    *,
    refuses_address: Callable[[IPAddress], bool],
    refuses_hostname: Callable[[str], bool],
) -> PublicTarget:
    """Resolve ``url`` once and reject it when its host name, or any address the name resolves to, is one the
    caller's rule refuses. The answer names the addresses that were checked, for a caller that then connects
    only to them (so a later DNS answer cannot move the connection).

    Raises:
        FetchError: a scheme other than http(s), no host, a bad port, an unresolvable name, or a refused
            host name or address.
    """
    scheme, hostname, port, literal_ip = _check_static(
        url, refuses_address=refuses_address, refuses_hostname=refuses_hostname,
    )
    if literal_ip is not None:
        return PublicTarget(scheme, hostname, port, (literal_ip,))

    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise UnresolvableHostError(f"Could not resolve hostname {hostname!r}: {e}") from e

    addresses: list[IPAddress] = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if refuses_address(ip):
            announce_refused(ip)
            raise BlockedAddressError(f"Blocked unsafe URL: hostname {hostname!r} resolves to {ip}")
        if ip not in addresses:
            addresses.append(ip)

    if not addresses:
        raise UnresolvableHostError(f"No addresses resolved for hostname {hostname!r}")
    return PublicTarget(scheme, hostname, port, tuple(addresses))


class HostCheckError(ValueError):
    """A host a user typed may not be connected to. The message is written for that user."""


def public_address_refusal(host: str) -> str:
    """What a user is told when a personal connector's host is not a public address.

    One text for every way a host can fail (private, loopback, link-local, metadata, an
    unknown name or a lookup that timed out), so it says nothing about the network behind
    the name.
    """
    return (
        f'"{host}" is not a public server address. Personal connectors can only connect to '
        "servers on public addresses. Ask an administrator to set up a team connector for "
        "servers on your network."
    )


async def vetted_addresses(
    host: str, *, lookup_timeout_s: float = 5.0, public_only: bool = False
) -> list[IPAddress]:
    """The addresses to connect to for ``host`` (a database server, say), looked up once.

    Connect to these, not to ``host``: a second lookup could answer differently. The rule
    model endpoints follow (``model_egress.address_refusal``) applies: link-local and cloud
    metadata addresses never, private or internal ones not while
    PIPESHUB_BLOCK_PRIVATE_ADDRESSES is on. Empty for a Unix socket path the deployment
    allows, which has nothing to look up.

    ``public_only`` is for a connector any user can create (personal scope): only public
    addresses, whatever the deployment setting. It never loosens the deployment's rule.

    Raises:
        HostCheckError: the host is refused, doesn't resolve, or its lookup timed out. The
            message does not say what a name resolves to, which would describe the
            deployment's network.
    """
    try:
        return await _vetted_addresses(host, lookup_timeout_s, public_only=public_only)
    except HostCheckError as e:
        if public_only:
            raise HostCheckError(public_address_refusal(host)) from e
        raise


async def _vetted_addresses(host: str, lookup_timeout_s: float, *, public_only: bool) -> list[IPAddress]:
    # model_egress imports this module.
    from app.utils.model_egress import parse_answers

    allow_private = not (public_only or private_addresses_blocked())
    private_reason = (
        f'"{host}" is a private or internal address, which this deployment does not allow '
        f"({PRIVATE_ADDRESS_SWITCH_ENV})."
    )
    # Database drivers read a path as a local Unix socket.
    if host.startswith("/"):
        if not allow_private:
            raise HostCheckError(private_reason)
        return []
    _check_hostname(host, allow_private=allow_private)

    ip = literal_ip(host)
    if ip is not None:
        addresses = [ip]
    else:
        try:
            infos = await asyncio.wait_for(
                asyncio.to_thread(socket.getaddrinfo, host, None, type=socket.SOCK_STREAM),
                lookup_timeout_s,
            )
        except (socket.gaierror, UnicodeError) as e:
            raise HostCheckError(f'Could not find a server named "{host}". Check the host name.') from e
        except TimeoutError as e:
            raise HostCheckError(f'Looking up "{host}" timed out. Check the host name.') from e
        addresses = parse_answers(infos)
        if not addresses:
            raise HostCheckError(f'Could not find a server named "{host}". Check the host name.')
    check_addresses(host, addresses, public_only=public_only)
    return addresses


def check_addresses(host: str, addresses: list[IPAddress], *, public_only: bool = False) -> None:
    """Apply ``vetted_addresses``' rule to addresses already looked up for ``host``.

    Raises:
        HostCheckError: when any of them may not be connected to.
    """
    # model_egress imports this module.
    from app.utils.model_egress import address_refusal

    allow_private = not (public_only or private_addresses_blocked())
    try:
        _check_hostname(host, allow_private=allow_private)
        reason = address_refusal(addresses, allow_private=allow_private)
        if reason is not None:
            raise HostCheckError(f'"{host}" is {reason}.')
    except HostCheckError as e:
        if public_only:
            raise HostCheckError(public_address_refusal(host)) from e
        raise


def _check_hostname(host: str, *, allow_private: bool) -> None:
    if host.lower().removesuffix(".") == "metadata.google.internal":
        announce_refused(host)
        raise HostCheckError(f'"{host}" is a cloud metadata address, which is never allowed.')
    if not allow_private and _hostname_is_blocked(host):
        announce_refused(host)
        raise HostCheckError(
            f'"{host}" is a private or internal address, which this deployment does not allow '
            f"({PRIVATE_ADDRESS_SWITCH_ENV})."
        )


def resolved_addresses(host: str) -> list[IPAddress]:
    """Every address ``host`` resolves to; empty when it doesn't resolve."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return []
    addresses: list[IPAddress] = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip not in addresses:
            addresses.append(ip)
    return addresses


def check_public_http_url_for_proxy(url: str) -> None:
    """The address check for a hop sent through the deployment's proxy
    (``app.utils.web_fetch_proxy``): refuse a blocked scheme, host name or literal address, and a
    name that resolves here to a blocked address. A name that does not resolve here is left to
    the proxy, which resolves it itself.

    Raises:
        FetchError: if the URL is refused.
    """
    try:
        resolve_public_http_target(url)
    except UnresolvableHostError:
        return


def validate_public_http_url(url: str, *, block_non_global: bool = True) -> None:
    """Public entry point for the SSRF guard above — reused by callers outside this module
    (e.g. MCP OAuth metadata discovery) so there is exactly one blocked-host policy for
    fetching admin-supplied URLs, instead of a second copy drifting out of sync.

    Raises:
        FetchError: if the URL's scheme/hostname/resolved address is disallowed.
    """
    resolve_public_http_target(url, block_non_global=block_non_global)


_MAX_REDIRECTS = 5
_FOLLOWED_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _is_redirect_status(status_code: int) -> bool:
    return HTTP_STATUS_MULTIPLE_CHOICES <= status_code < HTTP_STATUS_BAD_REQUEST


def _redirect_location(result: FetchResult) -> str | None:
    if result.status_code not in _FOLLOWED_REDIRECT_STATUSES:
        return None
    headers: dict[str, str] = result.headers
    return next((v for k, v in headers.items() if k.lower() == "location"), None)


# Hostname and userinfo characters that curl reads exactly as urllib does.
_CURL_SAFE_HOSTNAME = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*\.?")
_CURL_SAFE_USERINFO = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:%-]*")


def _curl_pinned_request(
    url: str, pin: PublicTarget
) -> "tuple[str, dict[CurlOpt, str | list[str]]]":
    """The URL and curl options that confine a curl_cffi request to ``pin``'s address.

    CURLOPT_RESOLVE is keyed on the hostname as curl reads it, and curl resolves a name that
    misses the entry by itself. curl reads some hosts differently from urllib (IDNA,
    percent-escapes, a backslash in the userinfo), so the URL is rebuilt around exactly the
    host the entry names, and anything curl could read another way is refused.
    """
    from curl_cffi import CurlOpt

    parts = urlsplit(url)
    # libcurl reads *_proxy from the environment by itself; a proxy would resolve the name again.
    curl_options: dict[CurlOpt, str | list[str]] = {CurlOpt.PROXY: ""}
    try:
        literal = ipaddress.ip_address(pin.host)
    except ValueError:
        literal = None
    if literal is not None:
        host = f"[{literal}]" if literal.version == 6 else str(literal)
    else:
        try:
            host = pin.host.encode("idna").decode("ascii")
        except UnicodeError as e:
            raise FetchError(f"Invalid hostname {pin.host!r}") from e
        if not _CURL_SAFE_HOSTNAME.fullmatch(host):
            raise FetchError(f"Unsupported characters in hostname {pin.host!r}")
        address = pin.pinned_address
        pinned = f"[{address}]" if address.version == 6 else str(address)
        curl_options[CurlOpt.RESOLVE] = [f"{host}:{pin.port}:{pinned}"]

    userinfo, at, _ = parts.netloc.rpartition("@")
    if at and not _CURL_SAFE_USERINFO.fullmatch(userinfo):
        raise FetchError("Unsupported characters in the URL's credentials")
    port = f":{parts.port}" if parts.port is not None else ""
    request_url = urlunsplit(
        (pin.scheme, f"{userinfo}{at}{host}{port}", parts.path, parts.query, "")
    )
    return request_url, curl_options


def _require_pinned_peer(peer_ip: str, pin: PublicTarget) -> None:
    """Backstop for the pin: never hand back a response that came from another address."""
    try:
        peer = ipaddress.ip_address(peer_ip)
    except ValueError:
        peer = None
    if peer != pin.pinned_address:
        raise FetchError(f"Connected to {peer_ip!r}, not the validated address for {pin.host!r}")


def _pinned_requests_adapter(
    pin: PublicTarget, base: "type[HTTPAdapter] | None" = None, **adapter_kwargs: object
) -> "HTTPAdapter":
    """A requests adapter that connects to ``pin``'s address, keeping the URL's host for the
    Host header, SNI and certificate verification. ``base`` is the adapter class to extend
    (e.g. cloudscraper's TLS adapter), built with ``adapter_kwargs``."""
    from requests.adapters import HTTPAdapter

    class PinnedAddressAdapter(base or HTTPAdapter):  # type: ignore[misc,valid-type]
        @override
        def build_connection_pool_key_attributes(
            self,
            request: "PreparedRequest",
            verify: bool | str,
            cert: tuple[str, str] | str | None = None,
        ) -> "tuple[_HostParams, _PoolKwargs]":
            host_params, pool_kwargs = super().build_connection_pool_key_attributes(request, verify, cert)
            if host_params["scheme"] == "https":
                pool_kwargs["server_hostname"] = host_params["host"].rstrip(".")  # pyright: ignore[reportGeneralTypeIssues]
            host_params["host"] = str(pin.pinned_address)
            return host_params, pool_kwargs

        @override
        def add_headers(self, request: "PreparedRequest", **kwargs: object) -> None:
            request.headers["Host"] = urlsplit(request.url or "").netloc.rpartition("@")[2]

    return PinnedAddressAdapter(**adapter_kwargs)


# ---------------------------------------------------------------------------
# Shared headers
# ---------------------------------------------------------------------------

def _build_headers(url: str, referer: str | None, extra: dict | None) -> dict:
    parsed = urlparse(url)
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
        "Referer": referer or f"{parsed.scheme}://{parsed.netloc}/",
    }
    if extra:
        headers.update(extra)
    return headers


# ---------------------------------------------------------------------------
# Strategy 1: curl_cffi with impersonation
# ---------------------------------------------------------------------------

def _get_supported_profiles() -> list[str]:
    try:
        from curl_cffi.requests import Session
    except ImportError:
        return []

    candidates = [
        "chrome131", "chrome124", "chrome120", "chrome119", "chrome116",
        "chrome110", "chrome107", "chrome104", "chrome101", "chrome100",
        "chrome99", "chrome"
    ]
    supported = []
    for p in candidates:
        try:
            s = Session(impersonate=p)
            s.close()
            supported.append(p)
        except Exception:
            continue
    return supported


_PROFILES: list[str] | None = None


def _get_profiles() -> list[str]:
    global _PROFILES
    if _PROFILES is None:
        _PROFILES = _get_supported_profiles()
    return _PROFILES


def _try_curl_cffi(
    url: str,
    headers: dict,
    timeout: int,
    use_http2: bool = True,
    profiles: list[str] | None = None,
    *,
    follow_redirects: bool = True,
    pin: PublicTarget | None = None,
    proxy: WebFetchProxy | None = None,
) -> FetchResult | None:
    """Try curl_cffi with rotating profiles or an explicit profile list.

    With ``follow_redirects=False`` a 3xx is returned as-is so the caller can validate the
    next hop. With ``pin`` the request goes only to that validated address; with ``proxy``
    it goes through that proxy instead.
    """
    try:
        from curl_cffi import CurlOpt
        from curl_cffi.requests import Session
    except ImportError:
        return None

    request_url, curl_options = (url, None) if pin is None else _curl_pinned_request(url, pin)
    session_options: dict[str, object] = {"trust_env": pin is None}
    if proxy is not None:
        session_options = {"trust_env": False, "proxy": proxy.url, "verify": proxy.verify}

    if profiles is None:
        available = _get_profiles()
        if not available:
            return None
        profiles_to_try = random.sample(available, min(3, len(available)))
    else:
        # Constrained mode: callsites can force a single profile.
        profiles_to_try = profiles

    if not profiles_to_try:
        return None

    for profile in profiles_to_try:
        try:
            with Session(
                impersonate=profile, timeout=timeout, curl_options=curl_options, **session_options
            ) as session:
                # Force HTTP/1.1 if requested (bypasses HTTP/2 fingerprinting)
                if not use_http2:
                    try:
                        session.curl.setopt(CurlOpt.HTTP_VERSION, 2)  # CURL_HTTP_VERSION_1_1
                    except Exception:
                        pass

                resp = session.get(request_url, headers=headers, allow_redirects=follow_redirects)
                if pin is not None:
                    _require_pinned_peer(resp.primary_ip, pin)

                if resp.status_code == HTTP_STATUS_OK or (
                    not follow_redirects and _is_redirect_status(resp.status_code)
                ):
                    return FetchResult(
                        status_code=resp.status_code,
                        text=resp.text,
                        content=resp.content,
                        headers=dict(resp.headers),
                        url=str(resp.url),
                        strategy=f"curl_cffi({profile}, h2={use_http2})",
                    )

                # 403 → try next profile
                if resp.status_code == HTTP_STATUS_FORBIDDEN:
                    logger.debug("403 for %s with profile %s", url, profile)
                    continue

                # Other non-retryable errors
                if HTTP_STATUS_BAD_REQUEST <= resp.status_code < HTTP_STATUS_CLIENT_ERROR_MAX:
                    return FetchResult(
                        status_code=resp.status_code,
                        text=resp.text,
                        content=resp.content,
                        headers=dict(resp.headers),
                        url=str(resp.url),
                        strategy=f"curl_cffi({profile})",
                    )

        except FetchError:
            raise
        except Exception:
            logger.debug("Exception for %s with profile %s", url, profile, exc_info=True)
            continue

    return None


# ---------------------------------------------------------------------------
# Strategy 2: cloudscraper
# ---------------------------------------------------------------------------

def _try_cloudscraper(
    url: str, headers: dict, timeout: int, *, follow_redirects: bool = True
) -> FetchResult | None:
    try:
        import cloudscraper
    except ImportError:
        return None

    try:
        scraper = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": False}
        )
        resp = scraper.get(
            url, headers=headers, timeout=timeout, allow_redirects=follow_redirects
        )

        if resp.status_code == HTTP_STATUS_OK or (
            not follow_redirects and _is_redirect_status(resp.status_code)
        ):
            return FetchResult(
                status_code=resp.status_code,
                text=resp.text,
                content=resp.content,
                headers=dict(resp.headers),
                url=resp.url,
                strategy="cloudscraper",
            )
    except Exception:
        pass

    return None


# ---------------------------------------------------------------------------
# Strategy 3: plain requests with stealth UA
# ---------------------------------------------------------------------------

def _try_requests(
    url: str,
    headers: dict[str, str],
    timeout: int,
    *,
    follow_redirects: bool = True,
    pin: PublicTarget | None = None,
    proxy: WebFetchProxy | None = None,
) -> FetchResult | None:
    try:
        import requests as req
    except ImportError:
        return None

    try:
        session = req.Session()
        if pin is not None:
            session.trust_env = False  # no environment proxies: a proxy would resolve the name again
            session.mount(f"{pin.scheme}://", _pinned_requests_adapter(pin))
        elif proxy is not None:
            session.trust_env = False
            session.proxies = {"http": proxy.url, "https": proxy.url}
            session.verify = proxy.verify
        session.headers.update(headers)

        # Add a realistic User-Agent (requests doesn't set one by default)
        ua_list = [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
        ]
        session.headers["User-Agent"] = random.choice(ua_list)

        resp = session.get(url, timeout=timeout, allow_redirects=follow_redirects)

        if resp.status_code == HTTP_STATUS_OK or (
            not follow_redirects and _is_redirect_status(resp.status_code)
        ):
            return FetchResult(
                status_code=resp.status_code,
                text=resp.text,
                content=resp.content,
                headers=dict(resp.headers),
                url=resp.url,
                strategy="requests",
            )
    except Exception:
        pass

    return None


# ---------------------------------------------------------------------------
# Main fetch function
# ---------------------------------------------------------------------------
MAX_RETRIES = 0
def fetch_url(
    url: str,
    *,
    headers: dict | None = None,
    referer: str | None = None,
    timeout: int = 15,
    max_retries: int = MAX_RETRIES,
    strategy: Literal["curl_cffi_h2", "curl_cffi_h1", "cloudscraper", "requests"] | None = None,
    profile: str | None = None,
    verbose: bool = False,
    block_private_hosts: bool = True,
) -> FetchResult:
    """
    Fetch a URL using a multi-strategy fallback chain.

    Tries (in order):
      1. curl_cffi with HTTP/2 impersonation (3 profiles)
      2. curl_cffi with HTTP/1.1 forced (3 profiles)
      3. cloudscraper (if installed)
      4. Plain requests

    Each top-level strategy is retried up to max_retries times with backoff.

    Args:
        url:         Target URL.
        headers:     Extra headers (optional).
        referer:     Referer header (auto-generated if None).
        timeout:     Request timeout in seconds.
        max_retries: Retries per strategy (the whole chain runs once).
        strategy:    Optional single strategy to run (no fallback chain).
        profile:     Optional curl_cffi profile to use (e.g. "chrome120").
        verbose:     Print which strategy is being tried.
        block_private_hosts: When True (default), refuse loopback, RFC1918,
            link-local, CGNAT, metadata-style hosts, and related SSRF-prone targets
            before any network I/O, re-validate every redirect hop (at most
            ``_MAX_REDIRECTS``), and connect each hop only to its validated address,
            without environment proxies or the cloudscraper strategy. With
            ``PIPESHUB_WEB_FETCH_VIA_PROXY`` on, a hop goes through the deployment's proxy
            instead (see ``app.utils.web_fetch_proxy``). Set False only
            for URLs an operator configured, never for URLs a user, a model or a
            third-party document supplied.

    Returns:
        FetchResult with .text, .content, .status_code, .strategy, etc.

    Raises:
        FetchError: If the URL or a redirect hop fails SSRF validation (when
            ``block_private_hosts`` is True), on too many redirects, if all strategies
            fail, or for unknown ``strategy`` values.
    """
    run = partial(
        _run_strategies,
        headers=headers,
        referer=referer,
        timeout=timeout,
        max_retries=max_retries,
        strategy=strategy,
        profile=profile,
        verbose=verbose,
    )
    if not block_private_hosts:
        return run(url, follow_redirects=True, pin=None)

    # Each hop is resolved once and pinned to that answer, so a second DNS answer
    # (rebinding) cannot move the connection somewhere the check never saw.
    current_url = url
    for _ in range(_MAX_REDIRECTS + 1):
        _reject_http_userinfo(current_url)
        proxy = web_fetch_proxy(current_url)
        if proxy is not None:
            check_public_http_url_for_proxy(current_url)
            result = run(current_url, follow_redirects=False, pin=None, proxy=proxy)
        else:
            target = resolve_public_http_target(current_url)
            result = _run_pinned_with_failover(run, current_url, target)
        location = _redirect_location(result)
        if location is None:
            return result
        current_url = urljoin(current_url, location)
    raise FetchError(f"Too many redirects (more than {_MAX_REDIRECTS})")


def _reject_http_userinfo(url: str) -> None:
    """Refuse ``user:pass@`` in a plain-HTTP URL: basic-auth credentials would cross the
    network in the clear. https keeps them (TLS-encrypted). Applies only to the untrusted
    (SSRF-guarded) fetch path."""
    parts = urlsplit(url)
    if parts.scheme == "http" and (parts.username or parts.password):
        raise FetchError("Credentials in the URL are not allowed over plain HTTP")


def _run_pinned_with_failover(
    run: "partial[FetchResult]", url: str, target: PublicTarget
) -> FetchResult:
    """Run the strategy chain against each validated address until one answers.

    A dual-stack host can return an unreachable address first (e.g. IPv6 with no route);
    the check validated every address, so any is safe to try. Retry only covers transport
    failure (the chain raising ``FetchError`` with no HTTP response); once any address
    returns a response it is used, per the redirect/response contract.
    """
    last_error: FetchError | None = None
    for address in target.addresses:
        try:
            return run(url, follow_redirects=False, pin=replace(target, addresses=(address,)))
        except FetchError as e:
            last_error = e
    raise last_error or FetchError(f"No reachable address for {url}")


def _run_strategies(
    url: str,
    *,
    headers: dict[str, str] | None,
    referer: str | None,
    timeout: int,
    max_retries: int,
    strategy: str | None,
    profile: str | None,
    verbose: bool,
    follow_redirects: bool,
    pin: PublicTarget | None,
    proxy: WebFetchProxy | None = None,
) -> FetchResult:
    req_headers = _build_headers(url, referer, headers)
    selected_profiles = [profile] if profile else None

    strategy_map = {
        "curl_cffi_h2": (
            "curl_cffi (HTTP/2)",
            lambda: _try_curl_cffi(
                url,
                req_headers,
                timeout,
                use_http2=True,
                profiles=selected_profiles,
                follow_redirects=follow_redirects,
                pin=pin,
                proxy=proxy,
            ),
        ),
        "curl_cffi_h1": (
            "curl_cffi (HTTP/1.1)",
            lambda: _try_curl_cffi(
                url,
                req_headers,
                timeout,
                use_http2=False,
                profiles=selected_profiles,
                follow_redirects=follow_redirects,
                pin=pin,
                proxy=proxy,
            ),
        ),
        "cloudscraper": (
            "cloudscraper",
            lambda: _try_cloudscraper(
                url, req_headers, timeout, follow_redirects=follow_redirects
            ),
        ),
        "requests": (
            "requests",
            lambda: _try_requests(
                url, req_headers, timeout, follow_redirects=follow_redirects, pin=pin, proxy=proxy
            ),
        ),
    }

    if strategy is not None and strategy not in strategy_map:
        raise FetchError(f"Unknown fetch strategy: {strategy}")
    if pin is not None or proxy is not None:
        # cloudscraper answers Cloudflare challenges by requesting URLs the challenge names
        # (cloudscraper/cloudflare.py follows its Location), past any hop check or pin.
        if strategy == "cloudscraper":
            raise FetchError("The cloudscraper strategy cannot fetch untrusted URLs")
        del strategy_map["cloudscraper"]
    strategies = [strategy_map[strategy]] if strategy is not None else list(strategy_map.values())

    errors: list[str] = []

    for name, strategy_fn in strategies:
        for attempt in range(max_retries + 1):
            if verbose:
                logger.debug("[%s] attempt %d/%d…", name, attempt + 1, max_retries + 1)

            try:
                result = strategy_fn()
                if result is not None:
                    if verbose:
                        logger.debug("Success via %s", result.strategy)
                    return result
            except Exception as e:
                errors.append(f"{e}")

            # Small backoff between retries of same strategy
            if attempt < max_retries:
                time.sleep(0.5 * (attempt + 1) + random.uniform(0, 0.3))

        if verbose:
            logger.debug("%s exhausted", name)

    raise FetchError(
        errors[0] if errors else "No error details."
    )


