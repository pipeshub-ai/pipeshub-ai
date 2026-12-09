"""The web connector's guard with PIPESHUB_WEB_FETCH_VIA_PROXY on: requests go through the
deployment's proxy, and what can be checked here still is."""

import asyncio
import socket
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.web import address_guard, fetch_strategy
from app.connectors.sources.web.address_guard import (
    GuardedResolver,
    UnsafeAddressError,
    check_proxied_target,
    guarded_session_kwargs,
    start_guard_proxy,
)
from app.utils.web_fetch_proxy import WebFetchProxy

PUBLIC = "93.184.215.14"
_ENV = ("PIPESHUB_WEB_FETCH_VIA_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "WEB_CONNECTOR_ALLOWED_HOSTS")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    address_guard._allowed_hosts.cache_clear()


def _answers(*addresses: str) -> list[tuple]:
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, 0)) for a in addresses]


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    resolve = MagicMock(return_value=_answers(PUBLIC))
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    return resolve


def _use_proxy(monkeypatch: pytest.MonkeyPatch, proxy: str) -> None:
    monkeypatch.setenv("PIPESHUB_WEB_FETCH_VIA_PROXY", "true")
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    monkeypatch.setenv("HTTP_PROXY", proxy)


class TestSessionKwargs:
    async def test_off_is_unchanged(self, monkeypatch) -> None:
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:8080")
        kwargs = guarded_session_kwargs(via_proxy=True)
        assert "trust_env" not in kwargs

    async def test_on_but_not_asked_for_is_unchanged(self, monkeypatch) -> None:
        _use_proxy(monkeypatch, "http://proxy.test:8080")
        assert "trust_env" not in guarded_session_kwargs()

    async def test_on_uses_the_environment_proxy(self, monkeypatch) -> None:
        _use_proxy(monkeypatch, "http://proxy.test:8080")
        kwargs = guarded_session_kwargs(via_proxy=True)
        assert kwargs["trust_env"] is True
        assert kwargs["connector"]._resolver._proxy_hosts == frozenset({"proxy.test"})  # type: ignore[attr-defined]


class TestResolver:
    async def test_the_configured_proxy_may_be_private(self, monkeypatch) -> None:
        resolver = GuardedResolver(proxy_hosts=frozenset({"proxy.test"}))
        answer = [{"hostname": "proxy.test", "host": "10.0.0.2", "port": 8080, "family": socket.AF_INET, "proto": 0, "flags": 0}]
        monkeypatch.setattr(resolver._resolver, "resolve", AsyncMock(return_value=answer))
        assert await resolver.resolve("proxy.test", 8080) == answer
        with pytest.raises(UnsafeAddressError):
            await resolver.resolve("other.test", 80)


class TestMiddleware:
    @staticmethod
    async def _send(url: str) -> AsyncMock:
        handler = AsyncMock(return_value="sent")
        request = MagicMock(url=url)
        await address_guard._guard_request(request, handler, via_proxy=True)
        return handler

    async def test_a_public_name_is_sent(self, dns) -> None:
        handler = await self._send("https://example.com/")
        handler.assert_awaited_once()

    async def test_a_name_that_does_not_resolve_here_is_sent(self, dns) -> None:
        dns.side_effect = socket.gaierror("no such host")
        handler = await self._send("https://only-the-proxy-knows.test/")
        handler.assert_awaited_once()

    @pytest.mark.parametrize("url", ["https://localhost/", "http://printer.local/"])
    async def test_a_blocked_name_is_refused(self, dns, url) -> None:
        dns.side_effect = socket.gaierror("no such host")
        with pytest.raises(UnsafeAddressError):
            await self._send(url)

    async def test_a_name_resolving_here_to_a_private_address_is_refused(self, dns) -> None:
        dns.return_value = _answers("172.16.0.9")
        with pytest.raises(UnsafeAddressError):
            await self._send("https://intranet.example/")


class TestCheckProxiedTarget:
    def test_public_and_unresolvable_pass(self, dns) -> None:
        check_proxied_target("https://example.com/")
        dns.side_effect = socket.gaierror("no such host")
        check_proxied_target("https://only-the-proxy-knows.test/")

    @pytest.mark.parametrize("url", ["https://10.1.2.3/", "http://169.254.169.254/", "https://localhost/"])
    def test_blocked_targets_are_refused(self, dns, url) -> None:
        with pytest.raises(UnsafeAddressError):
            check_proxied_target(url)


async def _through(port: int, request: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    await writer.drain()
    answer = await asyncio.wait_for(reader.read(), timeout=5)
    writer.close()
    return answer


class TestGuardProxyChains:
    @pytest.fixture
    async def upstream(self) -> AsyncIterator[tuple[int, list[bytes]]]:
        """A stand-in for the deployment's proxy: answers CONNECT with 200 then ``ok``, and a
        plain request with a page."""
        heads: list[bytes] = []

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            head = await reader.readuntil(b"\r\n\r\n")
            heads.append(head)
            if head.startswith(b"CONNECT"):
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\nok")
            else:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        yield server.sockets[0].getsockname()[1], heads
        server.close()

    @pytest.fixture
    async def guard_port(self) -> AsyncIterator[int]:
        proxy = await start_guard_proxy()
        yield proxy.sockets[0].getsockname()[1]
        proxy.close()

    async def test_connect_is_tunnelled_through_the_upstream_proxy(self, upstream, guard_port, monkeypatch, dns) -> None:
        port, heads = upstream
        _use_proxy(monkeypatch, f"http://user:p%40ss@127.0.0.1:{port}")
        dns.side_effect = socket.gaierror("no such host")
        answer = await _through(guard_port, b"CONNECT site.test:443 HTTP/1.1\r\nHost: site.test:443\r\n\r\n")
        assert answer.startswith(b"HTTP/1.1 200 Connection Established")
        assert answer.endswith(b"ok")
        assert heads[0].startswith(b"CONNECT site.test:443 HTTP/1.1\r\n")
        assert b"Proxy-Authorization: Basic dXNlcjpwQHNz" in heads[0]

    async def test_plain_http_is_forwarded_in_absolute_form(self, upstream, guard_port, monkeypatch, dns) -> None:
        port, heads = upstream
        _use_proxy(monkeypatch, f"http://127.0.0.1:{port}")
        answer = await _through(
            guard_port, b"GET http://example.com/a?b=1 HTTP/1.1\r\nHost: example.com\r\nProxy-Connection: keep-alive\r\n\r\n",
        )
        assert answer.endswith(b"ok")
        assert heads[0].startswith(b"GET http://example.com/a?b=1 HTTP/1.1\r\n")
        assert b"Connection: close" in heads[0] and b"Proxy-Connection" not in heads[0]

    @pytest.mark.parametrize("head", [
        b"CONNECT 10.0.0.1:443 HTTP/1.1\r\n\r\n",
        b"CONNECT 169.254.169.254:443 HTTP/1.1\r\n\r\n",
        b"GET http://localhost/secret HTTP/1.1\r\nHost: localhost\r\n\r\n",
    ])
    async def test_blocked_targets_never_reach_the_upstream(self, upstream, guard_port, monkeypatch, dns, head) -> None:
        port, heads = upstream
        _use_proxy(monkeypatch, f"http://127.0.0.1:{port}")
        answer = await _through(guard_port, head)
        assert answer.startswith(b"HTTP/1.1 403")
        assert heads == []


class TestFetchStrategyHops:
    def test_curl_proxy_options(self) -> None:
        from curl_cffi import CurlOpt

        assert fetch_strategy._curl_proxy_options(WebFetchProxy("http://p.test:1", None)) == {CurlOpt.PROXY: "http://p.test:1"}
        options = fetch_strategy._curl_proxy_options(WebFetchProxy("http://p.test:1", "/ca.pem"))
        assert options[CurlOpt.CAINFO] == "/ca.pem"

    def test_a_proxied_curl_hop_skips_the_peer_check(self) -> None:
        session = MagicMock(curl_options={})
        session.get.return_value = MagicMock(primary_ip="10.0.0.2", headers={}, status_code=200)
        hop = fetch_strategy._curl_hop(session, fetch_strategy._SessionGuard(session), "https://example.com/", {}, 5, None, None)
        assert hop.status == 200

    def test_a_proxied_scraper_checks_every_url_it_sends(self, dns) -> None:
        cloudscraper = pytest.importorskip("cloudscraper")
        scraper = cloudscraper.create_scraper()
        fetch_strategy._proxy_scraper(scraper, scraper.adapters["https://"], WebFetchProxy("http://p.test:1", "/ca.pem"))
        assert scraper.proxies == {"http": "http://p.test:1", "https": "http://p.test:1"}
        assert scraper.verify == "/ca.pem" and scraper.trust_env is False
        dns.return_value = _answers("10.0.0.5")
        with pytest.raises(UnsafeAddressError):
            scraper.adapters["https://"].send(MagicMock(url="https://intranet.example/"))

    def test_a_pinned_hop_after_a_proxied_one_drops_the_proxy(self) -> None:
        import ipaddress

        from app.utils.url_fetcher import PublicTarget

        cloudscraper = pytest.importorskip("cloudscraper")
        scraper = cloudscraper.create_scraper()
        tls_adapter = scraper.adapters["https://"]
        fetch_strategy._proxy_scraper(scraper, tls_adapter, WebFetchProxy("http://p.test:1", None))
        pin = PublicTarget("https", "example.com", 443, (ipaddress.ip_address(PUBLIC),))
        fetch_strategy._pin_scraper(scraper, tls_adapter, pin)
        assert scraper.proxies == {}

    async def test_curl_walk_goes_through_the_proxy(self, monkeypatch, dns) -> None:
        _use_proxy(monkeypatch, "http://p.test:1")
        seen: list[Any] = []

        async def in_thread(url: str, timeout: int, logger: Any, strategy: str, hop: Any) -> Any:  # noqa: ANN401
            seen.append(hop)
            return fetch_strategy._Hop(200, {}, b"ok")

        monkeypatch.setattr(fetch_strategy, "_hop_in_thread", in_thread)
        monkeypatch.setattr(fetch_strategy, "_CURL_PROFILES", ["chrome"])
        walk = fetch_strategy._HopWalk("https://example.com/", None, None, None, None, None)
        result = await fetch_strategy._hops_curl_cffi(walk, 5, MagicMock())
        assert result is not None and result.status_code == 200
        session = seen[0].args[0]
        from curl_cffi import CurlOpt

        assert session.curl_options == {CurlOpt.PROXY: "http://p.test:1"}
        assert seen[0].args[2] == "https://example.com/"  # the URL itself, not a pinned spelling
        assert seen[0].args[-1] is None
