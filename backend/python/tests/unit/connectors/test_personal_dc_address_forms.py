"""Personal Data Center Confluence and Jira connectors never reach an inward address.

Address spellings, DNS answers, rebinding, redirects and odd scope values, on both connectors.
No real network: socket.connect is replaced, getaddrinfo is replaced for invented names.
"""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import socket
from typing import Never
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.connectors.sources.atlassian.confluence_datacenter_personal.connector import (
    ConfluenceDataCenterPersonalConnector,
)
from app.connectors.sources.atlassian.jira_data_center.connector import (
    JiraDataCenterConnector,
)
from app.connectors.sources.atlassian.jira_data_center_personal.connector import (
    JiraDataCenterPersonalConnector,
)
from app.utils.url_fetcher import PRIVATE_ADDRESS_SWITCH_ENV

_REAL_GAI = socket.getaddrinfo

# Forms the guard might miss. All must open no socket for a personal connector.
_FORMS = [
    "http://[fd00::7]",                  # IPv6 ULA
    "http://[fd00:ec2::254]",            # AWS IPv6 IMDS
    "http://[fe80::1]",                  # IPv6 link-local
    "http://[::1]:8080",                 # IPv6 loopback
    "http://[::ffff:10.0.0.7]",          # IPv4-mapped private
    "http://[::ffff:169.254.169.254]",   # IPv4-mapped metadata
    "http://[64:ff9b::a00:7]",           # NAT64 of 10.0.0.7
    "http://[2002:a00:7::1]",            # 6to4 carrying 10.0.0.7
    "http://167772167",                  # decimal 10.0.0.7
    "http://0x0a000007",                 # hex 10.0.0.7
    "http://012.0.0.07",                 # octal 10.0.0.7
    "http://10.7",                       # short form 10.0.0.7
    "http://2852039166",                 # decimal 169.254.169.254
    "http://0.0.0.0:8080",
    "http://[::]:8080",
    "http://192.168.1.10",
    "http://172.16.0.5",
    "http://100.64.0.1",                 # CGNAT
    "http://100.100.100.200",            # Alibaba metadata
    "http://10.0.0.7:22",                # alternate port
    "http://10.0.0.7:6379",
    "http://public.example.com@10.0.0.7",  # userinfo trick
    "https://public.example.com@10.0.0.7",
    "https://u:p@10.0.0.7:8443",
    "http://10.0.0.7#@public.example.com",
    "http://10.0.0.7\\@public.example.com",
    "http://metadata.google.internal",
    "http://nas.local",
    "http://foo.localhost",
    "http://LOCALHOST.",
]


@pytest.fixture(autouse=True)
def _deployment_allows_private(monkeypatch) -> None:
    monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
    # Direct dials only: a developer's proxy settings must not decide the path.
    monkeypatch.setattr("urllib.request.getproxies", dict)
    monkeypatch.setattr("urllib.request.proxy_bypass", lambda host: False)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def connects(monkeypatch: pytest.MonkeyPatch) -> list:
    """Records every connect target; refuses all of them."""
    seen: list = []

    def _connect(self, address) -> Never:
        seen.append(address)
        raise ConnectionRefusedError("probe: no real connection")

    def _connect_ex(self, address) -> int:
        seen.append(address)
        return 111

    monkeypatch.setattr(socket.socket, "connect", _connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _connect_ex)
    return seen


def _fake_dns(monkeypatch, table: dict[str, list[list[str]]]) -> dict[str, int]:
    """table[name] is a list of answers; each lookup pops the next (the last repeats)."""
    calls: dict[str, int] = {}

    def gai(host, *a, **kw) -> list[tuple]:
        if host in table:
            n = calls.get(host, 0)
            calls[host] = n + 1
            answers = table[host][min(n, len(table[host]) - 1)]
            out = []
            for ip in answers:
                fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
                sa = (ip, a[0] or 0, 0, 0) if fam == socket.AF_INET6 else (ip, a[0] or 0)
                out.append((fam, socket.SOCK_STREAM, 6, "", sa))
            return out
        if any(c.isalpha() for c in str(host)) and not str(host).lower().startswith("0x") and host not in ("localhost",):
            raise socket.gaierror(socket.EAI_NONAME, "probe: no real DNS")
        return _REAL_GAI(host, *a, **kw)

    monkeypatch.setattr(socket, "getaddrinfo", gai)
    return calls


def _deps(config) -> tuple[logging.Logger, MagicMock, MagicMock, MagicMock]:
    logger = logging.getLogger("test.personal.dc.forms")
    logger.setLevel(logging.CRITICAL)
    processor = MagicMock()
    processor.org_id = "org-1"
    processor.initialize = AsyncMock()
    processor.get_user_by_user_id = AsyncMock(return_value=None)
    cs = MagicMock()
    cs.get_config = AsyncMock(return_value=config)
    return logger, processor, MagicMock(), cs


def _auth(base_url, auth_type="API_TOKEN") -> dict[str, dict[str, str]]:
    if auth_type == "BASIC_AUTH":
        return {"auth": {"authType": "BASIC_AUTH", "baseUrl": base_url, "username": "u", "password": "p"}}
    return {"auth": {"authType": "API_TOKEN", "baseUrl": base_url, "apiToken": "pat"}}


def _make(
    kind, base_url, scope="personal", auth_type="API_TOKEN",
) -> ConfluenceDataCenterPersonalConnector | JiraDataCenterPersonalConnector | JiraDataCenterConnector:
    deps = _deps(_auth(base_url, auth_type))
    if kind == "confluence":
        return ConfluenceDataCenterPersonalConnector(*deps, "c1", scope, "user-1")
    if kind == "jira":
        return JiraDataCenterPersonalConnector(*deps, "j1", scope, "user-1")
    return JiraDataCenterConnector(*deps, "t1", scope, "admin-1")


async def _drive(conn) -> str:
    """Where the connector stopped: ``"init"`` if init refused the address, else ``"request"``
    (init succeeded and the connection test failed). Any other exception fails the test."""
    try:
        if not await conn.init():
            return "init"
        # A TransportError is the dial this test refuses, or a failed lookup of an invented name.
        with contextlib.suppress(httpx.TransportError):
            assert await conn.test_connection_and_access() is False
        return "request"
    finally:
        await conn.cleanup()


def _private(addr) -> bool:
    ip = ipaddress.ip_address(addr[0].split("%")[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not ip.is_global


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", _FORMS)
@pytest.mark.parametrize("kind", ["confluence", "jira"])
async def test_address_forms_open_no_socket(connects, monkeypatch, kind, base_url) -> None:
    _fake_dns(monkeypatch, {})
    await _drive(_make(kind, base_url))
    assert connects == [], f"connect attempted: {connects}"


@pytest.mark.asyncio
@pytest.mark.parametrize("answers", [["10.0.0.7"], ["93.184.216.34", "10.0.0.7"], ["fd00::7"], ["127.0.0.1"], ["169.254.169.254"]])
@pytest.mark.parametrize("kind", ["confluence", "jira"])
async def test_dns_name_to_private_opens_no_socket(connects, monkeypatch, kind, answers) -> None:
    _fake_dns(monkeypatch, {"wiki.attacker.example": [answers]})
    await _drive(_make(kind, "https://wiki.attacker.example"))
    assert connects == [], f"connect attempted: {connects}"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["confluence", "jira"])
async def test_dns_rebinding_connects_only_to_checked_public_address(connects, monkeypatch, kind) -> None:
    # First answer public, every later answer private: only the checked public address is dialled.
    _fake_dns(monkeypatch, {"rebind.example.net": [["93.184.216.34"], ["10.0.0.7"]]})
    assert await _drive(_make(kind, "http://rebind.example.net")) == "request"
    assert connects, "expected a refused connect to the public address"
    assert not [a for a in connects if _private(a)], f"private connect: {connects}"


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["http://10.0.0.7/rest/api/2/serverInfo", "http://127.0.0.1:8080/", "http://169.254.169.254/latest/meta-data/", "http://[::ffff:10.0.0.7]/"])
async def test_redirect_public_to_private_is_refused(connects, monkeypatch, target) -> None:
    """A public host answering 302 to an inward address: the hop is refused, no socket opened."""
    from app.sources.client.http import address_guard

    real = address_guard.GuardedTransport

    class Redirecting:
        def __init__(self, url, *, allow_private, inner=None, public_only=False) -> None:
            self._host = httpx.URL(url).host
            self._real = None if self._host == "jira.public.example" else real(
                url, allow_private=allow_private, inner=inner, public_only=public_only,
            )

        async def handle_async_request(self, request) -> httpx.Response:
            if self._real is None:
                return httpx.Response(302, headers={"Location": target}, request=request)
            return await self._real.handle_async_request(request)

        async def aclose(self) -> None:
            if self._real is not None:
                await self._real.aclose()

    monkeypatch.setattr(address_guard, "GuardedTransport", Redirecting)
    _fake_dns(monkeypatch, {})
    conn = _make("jira", "https://jira.public.example")
    assert await conn.init() is True
    client = conn.external_client.get_client()
    from app.sources.client.http.http_request import HTTPRequest

    with pytest.raises(Exception) as err:
        await client.execute(HTTPRequest(url="https://jira.public.example/rest/api/2/myself", method="GET"))
    await conn.cleanup()
    assert connects == [], f"connect attempted: {connects}"
    assert "allowed" in str(err.value) or "Blocked" in str(err.value) or isinstance(err.value, address_guard.AddressNotAllowedError), repr(err.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["", None, "PERSONAL", "Personal", "org", "Team"])
async def test_odd_scope_values_get_the_strict_rule(connects, monkeypatch, scope) -> None:
    _fake_dns(monkeypatch, {})
    await _drive(_make("jira", "http://10.0.0.7:8080", scope=scope))
    assert connects == []


@pytest.mark.asyncio
async def test_team_scope_still_follows_deployment_rule(connects, monkeypatch) -> None:
    _fake_dns(monkeypatch, {})
    assert await _drive(_make("team", "http://10.0.0.7:8080", scope="team")) == "request"
    assert connects and connects[0][0] == "10.0.0.7", "team connector should still reach a LAN host"
    connects.clear()
    monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, "true")
    await _drive(_make("team", "http://10.0.0.7:8080", scope="team"))
    assert connects == [], "with the switch on, team is refused too"


@pytest.mark.asyncio
async def test_team_scope_loopback_and_metadata_refused(connects, monkeypatch) -> None:
    _fake_dns(monkeypatch, {})
    for url in ("http://127.0.0.1:8080", "http://169.254.169.254"):
        await _drive(_make("team", url, scope="team"))
    assert connects == []


@pytest.mark.asyncio
async def test_public_address_is_dialled(connects, monkeypatch) -> None:
    """Positive control: a personal connector on a public address is not blocked."""
    _fake_dns(monkeypatch, {"jira.public.example": [["93.184.216.34"]]})
    assert await _drive(_make("jira", "http://jira.public.example")) == "request"
    assert connects and connects[0][0] == "93.184.216.34"
