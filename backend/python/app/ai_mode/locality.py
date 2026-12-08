"""Whether a model endpoint's URL may be declared local (``locality: "local"`` on a model entry).

Reads the URL text only and never resolves a name: a declaration, not proof. The address a connection actually
reaches is checked when it is dialled. Node's twin is ``backend/nodejs/apps/src/modules/ai_mode/locality.ts``; both
classify every row of ``contracts/ai-mode/locality-cases.json`` the same way.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Final
from urllib.parse import urlsplit

from app.utils.url_fetcher import (
    _BLOCKED_HOSTNAMES,
    _CLOUD_METADATA_ADDRESSES,
    IPAddress,
    is_never_allowed_address,
    literal_ip,
)

LOCAL_NETWORKS: Final = tuple(
    ipaddress.ip_network(network)
    for network in (
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "::1/128",
        "fc00::/7",
    )
)
LOCAL_NAME_SUFFIXES: Final = (".home.arpa", ".internal", ".lan", ".local", ".localhost")
# A name with one of these labels anywhere is treated as a cloud metadata service (metadata.google.internal,
# instance-data.ec2.internal, instance-data.<region>.compute.internal, and anything under them), checked before the
# suffixes above.
METADATA_LABELS: Final = frozenset({"instance-data", "metadata"})
METADATA_ADDRESSES: Final = _CLOUD_METADATA_ADDRESSES
# url_fetcher's blocked names, without localhost: a model on this machine is local.
METADATA_HOSTNAMES: Final = frozenset(_BLOCKED_HOSTNAMES - {"localhost"})

_PRINTABLE_ASCII = re.compile(r"[\x21-\x7e]*")
_HOST_NAME = re.compile(r"[a-z0-9._-]+")
_AUTHORITY = re.compile(r"[a-z][a-z0-9+.-]*://([^/?#]*)", re.IGNORECASE)
# WHATWG URL parsing reads a host whose last label is a number as an IPv4 address, and refuses it if it is not one.
_NUMERIC_LABEL = re.compile(r"(?:0x[0-9a-f]*|[0-9]+)")


def _address_is_local(ip: IPAddress) -> bool:
    # Link-local, unspecified, metadata and zoned IPv6 addresses (`fd00:ec2::254%eth0`), as url_fetcher refuses them.
    if is_never_allowed_address(ip):
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip in METADATA_ADDRESSES:
        return False
    return any(ip.version == network.version and ip in network for network in LOCAL_NETWORKS)


def _name_is_local(host: str) -> bool:
    labels = host.split(".")
    if "" in labels or _NUMERIC_LABEL.fullmatch(labels[-1]):
        return False
    if not METADATA_LABELS.isdisjoint(labels) or host in METADATA_HOSTNAMES:
        return False
    return host == "localhost" or len(labels) == 1 or host.endswith(LOCAL_NAME_SUFFIXES)


def endpoint_is_local(url: str | None) -> bool:
    """True when ``url``'s host is this machine or a private network: loopback, RFC 1918, CGNAT, ULA, ``localhost``,
    a single-label name, or a ``.internal``/``.local``/``.lan``/``.home.arpa`` name. Metadata services, link-local,
    NAT64/6to4/Teredo, public addresses and names, and anything that does not parse are not local."""
    if not url or not _PRINTABLE_ASCII.fullmatch(url) or "\\" in url:
        return False
    text = url if "://" in url else f"http://{url}"
    # The authority as written. Empty (`http:///v1`, `//host`) or percent-encoded, the two languages' URL parsers
    # would read different hosts out of it.
    authority = _AUTHORITY.match(text)
    if authority is None or authority.group(1) == "" or "%" in authority.group(1):
        return False
    try:
        parts = urlsplit(text)
        host = parts.hostname
        parts.port  # noqa: B018 - raises on a port that is not a number from 0 to 65535
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    host = host.removesuffix(".")
    if not host:
        return False
    ip = literal_ip(host)
    if ip is not None:
        return _address_is_local(ip)
    if not _HOST_NAME.fullmatch(host):
        return False
    return _name_is_local(host)
