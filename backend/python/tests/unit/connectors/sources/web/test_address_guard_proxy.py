"""The web connector's guard with PIPESHUB_WEB_FETCH_VIA_PROXY on: requests go through the
deployment's proxy, and what can be checked here still is."""

import asyncio
import socket
from collections.abc import AsyncIterator, Iterator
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
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    address_guard._allowed_hosts.cache_clear()
    yield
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

    async def test_on_never_lets_aiohttp_pick_a_proxy(self, monkeypatch) -> None:
        # aiohttp's own environment lookup ignores ALL_PROXY and https:// proxies, so the
        # middleware routes each request instead.
        _use_proxy(monkeypatch, "http://proxy.test:8080")
        kwargs = guarded_session_kwargs(via_proxy=True)
        assert "trust_env" not in kwargs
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
    @pytest.fixture(autouse=True)
    def proxied(self, monkeypatch) -> None:
        _use_proxy(monkeypatch, "http://proxy.test:8080")

    @staticmethod
    async def _send(url: str, *, via_proxy: bool = True) -> tuple[AsyncMock, MagicMock]:
        handler = AsyncMock(return_value="sent")
        request = MagicMock(url=url)
        await address_guard._guard_request(request, handler, via_proxy=via_proxy)
        return handler, request

    async def test_a_public_name_is_sent_through_the_proxy(self, dns) -> None:
        from yarl import URL

        handler, request = await self._send("https://example.com/")
        handler.assert_awaited_once()
        request.update_proxy.assert_called_once_with(URL("http://proxy.test:8080"), None, None)

    async def test_all_proxy_alone_is_used(self, dns, monkeypatch) -> None:
        from yarl import URL

        for name in ("HTTP_PROXY", "HTTPS_PROXY"):
            monkeypatch.delenv(name)
        monkeypatch.setenv("ALL_PROXY", "http://all.test:3128")
        _, request = await self._send("https://example.com/")
        request.update_proxy.assert_called_once_with(URL("http://all.test:3128"), None, None)

    async def test_an_https_proxy_with_credentials_is_used_and_its_credentials_kept_apart(self, dns, monkeypatch) -> None:
        import aiohttp
        from yarl import URL

        monkeypatch.setenv("HTTPS_PROXY", "https://user:p%40ss@secure-proxy.test:8443")
        _, request = await self._send("https://example.com/")
        request.update_proxy.assert_called_once_with(
            URL("https://secure-proxy.test:8443"), aiohttp.BasicAuth("user", "p@ss"), None,
        )

    async def test_no_proxy_sends_directly(self, dns, monkeypatch) -> None:
        monkeypatch.setenv("NO_PROXY", "example.com")
        handler, request = await self._send("https://example.com/")
        handler.assert_awaited_once()
        request.update_proxy.assert_not_called()

    async def test_a_session_not_asked_for_a_proxy_never_gets_one(self, dns) -> None:
        _, request = await self._send("https://example.com/", via_proxy=False)
        request.update_proxy.assert_not_called()

    async def test_a_literal_public_address_is_sent_through_the_proxy(self, dns) -> None:
        _, request = await self._send(f"https://{PUBLIC}/")
        request.update_proxy.assert_called_once()

    async def test_a_name_that_does_not_resolve_here_is_sent(self, dns) -> None:
        dns.side_effect = socket.gaierror("no such host")
        handler, _ = await self._send("https://only-the-proxy-knows.test/")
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

    @pytest.fixture(params=["no_proxy", "other_scheme_only"])
    def proxy_host_is_direct(self, request, monkeypatch) -> None:
        """No proxy applies to an http URL that names the proxy's own host."""
        if request.param == "no_proxy":
            monkeypatch.setenv("NO_PROXY", "proxy.test")
        else:
            monkeypatch.delenv("HTTP_PROXY")

    @staticmethod
    async def _connect(url: str) -> MagicMock:
        """Send a request no proxy applies to, and look its host up as aiohttp's connector does."""
        from yarl import URL

        resolver = GuardedResolver(proxy_hosts=frozenset({"proxy.test"}))

        async def connect(request: MagicMock) -> str:
            await resolver.resolve(request.url.host, request.url.port)
            return "sent"

        request = MagicMock(url=URL(url), proxy=None)
        assert await address_guard._guard_request(request, connect, via_proxy=True) == "sent"
        return request

    @pytest.mark.parametrize("url", ["http://proxy.test:9000/", "http://PROXY.test.:9000/"])
    async def test_the_proxy_host_itself_is_checked_when_reached_directly(self, dns, proxy_host_is_direct, url) -> None:
        dns.return_value = _answers("10.0.0.2")
        with pytest.raises(UnsafeAddressError):
            await self._connect(url)

    async def test_a_direct_proxy_host_that_does_not_resolve_is_not_reached(self, dns, proxy_host_is_direct) -> None:
        dns.side_effect = socket.gaierror("no such host")
        with pytest.raises(OSError):
            await self._connect("http://proxy.test:9000/")

    async def test_a_direct_proxy_host_on_a_public_address_is_sent(self, dns, proxy_host_is_direct) -> None:
        request = await self._connect("http://proxy.test:9000/")
        request.update_proxy.assert_not_called()

    async def test_a_direct_proxy_host_the_operator_allows_is_sent(self, dns, proxy_host_is_direct, monkeypatch) -> None:
        monkeypatch.setenv("WEB_CONNECTOR_ALLOWED_HOSTS", "proxy.test")
        address_guard._allowed_hosts.cache_clear()
        dns.return_value = _answers("10.0.0.2")
        await self._connect("http://proxy.test:9000/")


class TestSessionThroughTheProxy:
    """A real guarded aiohttp session: every request, each redirect hop included, reaches the
    deployment's proxy, picked by ``web_fetch_proxy`` (ALL_PROXY here, which aiohttp alone ignores)."""

    @pytest.fixture
    async def stub_proxy(self) -> AsyncIterator[tuple[int, list[bytes]]]:
        heads: list[bytes] = []

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            while True:
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, ConnectionError):
                    break
                heads.append(head)
                if head.startswith(b"GET http://first.test/"):
                    writer.write(b"HTTP/1.1 302 Found\r\nLocation: http://second.test/page\r\nContent-Length: 0\r\n\r\n")
                elif head.startswith(b"GET http://to-the-proxy.test/"):
                    own_port = writer.get_extra_info("sockname")[1]
                    writer.write(
                        f"HTTP/1.1 302 Found\r\nLocation: http://proxy.test:{own_port}/metrics\r\nContent-Length: 0\r\n\r\n".encode()
                    )
                else:
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        yield server.sockets[0].getsockname()[1], heads
        server.close()

    async def test_every_hop_goes_through_all_proxy(self, stub_proxy, monkeypatch, dns) -> None:
        import aiohttp

        port, heads = stub_proxy
        monkeypatch.setenv("PIPESHUB_WEB_FETCH_VIA_PROXY", "true")
        monkeypatch.setenv("ALL_PROXY", f"http://127.0.0.1:{port}")
        async with aiohttp.ClientSession(**guarded_session_kwargs(via_proxy=True)) as session:  # type: ignore[arg-type]
            async with session.get("http://first.test/") as response:
                assert response.status == 200
                assert await response.read() == b"ok"
        assert [h.split(b"\r\n", 1)[0] for h in heads] == [
            b"GET http://first.test/ HTTP/1.1",
            b"GET http://second.test/page HTTP/1.1",
        ]

    async def test_a_redirect_to_a_private_name_never_reaches_the_proxy(self, stub_proxy, monkeypatch, dns) -> None:
        import aiohttp

        port, heads = stub_proxy
        monkeypatch.setenv("PIPESHUB_WEB_FETCH_VIA_PROXY", "true")
        monkeypatch.setenv("ALL_PROXY", f"http://127.0.0.1:{port}")
        dns.side_effect = lambda host, *a, **k: _answers("10.0.0.7" if host == "second.test" else PUBLIC)
        async with aiohttp.ClientSession(**guarded_session_kwargs(via_proxy=True)) as session:  # type: ignore[arg-type]
            with pytest.raises(UnsafeAddressError):
                await session.get("http://first.test/")
        assert [h.split(b"\r\n", 1)[0] for h in heads] == [b"GET http://first.test/ HTTP/1.1"]

    @pytest.mark.parametrize("proxied_first", [True, False], ids=["after_a_proxied_request", "alone"])
    async def test_a_direct_request_is_held_to_the_address_it_connects_to(
        self, stub_proxy, monkeypatch, dns, proxied_first,
    ) -> None:
        """Another lookup of the name answers with a public address; the connection's own does not."""
        import aiohttp

        port, heads = stub_proxy
        _use_proxy(monkeypatch, f"http://proxy.test:{port}")
        monkeypatch.setenv("NO_PROXY", "proxy.test")
        kwargs = guarded_session_kwargs(via_proxy=True)
        private = [{"hostname": "proxy.test", "host": "127.0.0.1", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}]
        monkeypatch.setattr(kwargs["connector"]._resolver._resolver, "resolve", AsyncMock(return_value=private))  # type: ignore[attr-defined]
        async with aiohttp.ClientSession(**kwargs) as session:  # type: ignore[arg-type]
            if proxied_first:
                async with session.get("http://site.test/") as response:
                    assert await response.read() == b"ok"
            with pytest.raises(UnsafeAddressError):
                await session.get(f"http://proxy.test:{port}/metrics")
        assert not [h for h in heads if b"/metrics" in h]

    async def test_a_redirect_to_the_proxy_host_itself_is_refused(self, stub_proxy, monkeypatch, dns) -> None:
        import aiohttp

        port, heads = stub_proxy
        _use_proxy(monkeypatch, f"http://proxy.test:{port}")
        monkeypatch.setenv("NO_PROXY", "proxy.test")

        def answer(host: str, port: int | None = None, *_: object, **__: object) -> list[tuple]:
            address = "127.0.0.1" if host == "proxy.test" else PUBLIC
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port or 0))]

        dns.side_effect = answer
        async with aiohttp.ClientSession(**guarded_session_kwargs(via_proxy=True)) as session:  # type: ignore[arg-type]
            # The proxy, on a private address, still carries a request to a public site...
            async with session.get("http://site.test/") as response:
                assert await response.read() == b"ok"
            # ...but a site can't send the session to the proxy's own host.
            with pytest.raises(UnsafeAddressError):
                await session.get("http://to-the-proxy.test/")
        assert [h.split(b"\r\n", 1)[0] for h in heads] == [
            b"GET http://site.test/ HTTP/1.1",
            b"GET http://to-the-proxy.test/ HTTP/1.1",
        ]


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
        fetch_strategy._proxy_scraper(
            scraper, scraper.adapters["https://"], WebFetchProxy("http://p.test:1", "/ca.pem"), "https://intranet.example/a",
        )
        assert scraper.proxies == {"http": "http://p.test:1", "https": "http://p.test:1"}
        assert scraper.verify == "/ca.pem" and scraper.trust_env is False
        dns.return_value = _answers("10.0.0.5")
        with pytest.raises(UnsafeAddressError):
            scraper.adapters["https://"].send(MagicMock(url="https://intranet.example/"))

    @pytest.mark.parametrize("follow_up", [
        "https://other.example/",  # another public host
        "https://intranet.example/",  # an internal host the Web connector's allowlist opens
        "http://example.com/",  # the same host on another scheme
        "https://example.com:8443/",  # the same host on another port
    ])
    def test_a_proxied_scraper_sends_only_to_the_hops_origin(self, dns, monkeypatch, follow_up) -> None:
        from requests.adapters import HTTPAdapter

        cloudscraper = pytest.importorskip("cloudscraper")
        monkeypatch.setenv("WEB_CONNECTOR_ALLOWED_HOSTS", "intranet.example")
        address_guard._allowed_hosts.cache_clear()
        sent = MagicMock(return_value="sent")
        monkeypatch.setattr(HTTPAdapter, "send", sent)
        scraper = cloudscraper.create_scraper()
        fetch_strategy._proxy_scraper(
            scraper, scraper.adapters["https://"], WebFetchProxy("http://p.test:1", None), "https://example.com/start",
        )
        # A solved challenge's own follow-up to the origin goes out...
        assert scraper.adapters["https://"].send(MagicMock(url="https://example.com/after-challenge")) == "sent"
        # ...but a Location anywhere else is refused before anything is sent.
        sent.reset_mock()
        adapter = scraper.adapters["https://" if follow_up.startswith("https") else "http://"]
        with pytest.raises(UnsafeAddressError):
            adapter.send(MagicMock(url=follow_up))
        sent.assert_not_called()

    def test_a_pinned_hop_after_a_proxied_one_drops_the_proxy(self) -> None:
        import ipaddress

        from app.utils.url_fetcher import PublicTarget

        cloudscraper = pytest.importorskip("cloudscraper")
        scraper = cloudscraper.create_scraper()
        tls_adapter = scraper.adapters["https://"]
        fetch_strategy._proxy_scraper(scraper, tls_adapter, WebFetchProxy("http://p.test:1", None), "https://example.com/")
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
