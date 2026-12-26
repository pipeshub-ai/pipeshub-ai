"""Unit tests for app.connectors.sources.web.address_guard."""

import asyncio
import ipaddress
import socket
from collections.abc import AsyncIterator, Callable, Iterator
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from app.connectors.sources.web import address_guard
from app.connectors.sources.web.address_guard import (
    GuardedResolver,
    UnsafeAddressError,
    addresses_reached,
    create_guarded_session,
    is_unsafe_url,
    resolve_target,
    start_guard_proxy,
)
from app.utils.url_fetcher import PublicTarget
from harness_core.testing.virtual_time import run_on_virtual_time

PUBLIC = ipaddress.ip_address("93.184.215.14")


def _answers(*addresses: ipaddress.IPv4Address | ipaddress.IPv6Address) -> list[tuple]:
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (str(ip), 0)) for ip in addresses]


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Resolve every host to PUBLIC, or to what the test sets on the returned mock."""
    resolve = MagicMock(return_value=_answers(PUBLIC))
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    return resolve


class TestResolveTarget:
    async def test_public_host_is_pinned_to_its_address(self, dns) -> None:
        target = await resolve_target("https://example.com/page")
        assert target is not None
        assert (target.host, target.port, target.pinned_address) == ("example.com", 443, PUBLIC)

    @pytest.mark.parametrize("url", [
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8088/",
        "http://[::1]/",
        "http://10.1.2.3/",
        "http://100.100.100.200/",
        "http://localhost/",
        "file:///etc/passwd",
        "gopher://example.com/",
        "http://example.com:notaport/",
    ])
    async def test_refuses_non_public_or_non_http_urls(self, dns, url) -> None:
        with pytest.raises(UnsafeAddressError):
            await resolve_target(url)

    async def test_refuses_a_host_with_any_private_address(self, dns) -> None:
        dns.return_value = _answers(PUBLIC, ipaddress.ip_address("192.168.0.10"))
        with pytest.raises(UnsafeAddressError):
            await resolve_target("http://rebind.example/")

    @pytest.mark.parametrize("url", ["http://[::1/", "http://[not-an-address]/"])
    async def test_a_malformed_url_is_refused(self, dns, url) -> None:
        with pytest.raises(UnsafeAddressError):
            await resolve_target(url)
        assert await is_unsafe_url(url) is True

    async def test_a_host_that_does_not_resolve_is_not_refused(self, dns) -> None:
        dns.side_effect = socket.gaierror("no such host")
        assert await resolve_target("http://nowhere.example/") is None
        assert await is_unsafe_url("http://nowhere.example/") is False


@pytest.fixture
def allowed_hosts(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    def _allow(value: str) -> None:
        monkeypatch.setenv(address_guard.ALLOWED_HOSTS_ENV, value)
        address_guard._allowed_hosts.cache_clear()
    yield _allow
    address_guard._allowed_hosts.cache_clear()


class TestAllowedHosts:
    async def test_an_allowed_host_on_a_private_address_is_pinned(self, dns, allowed_hosts) -> None:
        allowed_hosts("web-fixtures, wiki.corp.example")
        dns.return_value = _answers(ipaddress.ip_address("172.18.0.5"))
        target = await resolve_target("http://web-fixtures:8080/site/")
        assert target is not None
        assert (target.host, target.port, target.pinned_address) == ("web-fixtures", 8080, ipaddress.ip_address("172.18.0.5"))

    async def test_other_private_hosts_stay_refused(self, dns, allowed_hosts) -> None:
        allowed_hosts("web-fixtures")
        dns.return_value = _answers(ipaddress.ip_address("172.18.0.6"))
        assert await is_unsafe_url("http://intranet.example/") is True
        assert await is_unsafe_url("http://10.0.0.1/") is True

    @pytest.mark.parametrize("address", ["169.254.169.254", "fd00:ec2::254", "100.100.100.200", "::ffff:169.254.169.254"])
    async def test_an_allowed_host_can_not_reach_cloud_metadata(self, dns, allowed_hosts, address) -> None:
        allowed_hosts("web-fixtures")
        dns.return_value = _answers(ipaddress.ip_address(address))
        assert await is_unsafe_url("http://web-fixtures/") is True

    async def test_the_session_resolver_lets_an_allowed_host_through(self, monkeypatch, allowed_hosts) -> None:
        allowed_hosts("web-fixtures")
        resolver = GuardedResolver()
        answer = [{"hostname": "web-fixtures", "host": "172.18.0.5", "port": 80, "family": socket.AF_INET, "proto": 0, "flags": 0}]
        monkeypatch.setattr(resolver._resolver, "resolve", AsyncMock(return_value=answer))
        assert await resolver.resolve("web-fixtures", 80) == answer
        await resolver.close()


class TestPublicHttpsOnly:
    """A person's own OAuth app: its token URL is an address they typed, so every request, a
    redirect too, is https to a public address, whatever the admin opened to the Web connector."""

    @staticmethod
    def _request(url: str) -> MagicMock:
        request = MagicMock()
        request.url = url
        return request

    @pytest.mark.parametrize("url", ["http://idp.example/token", "http://93.184.215.14/token"])
    async def test_a_plain_http_request_is_refused_before_it_is_sent(self, url) -> None:
        handler = AsyncMock()
        with pytest.raises(UnsafeAddressError):
            await address_guard._guard_request(self._request(url), handler, public_https_only=True)
        handler.assert_not_awaited()

    async def test_an_https_request_is_sent(self) -> None:
        handler = AsyncMock(return_value="answer")
        request = self._request("https://idp.example/token")
        assert await address_guard._guard_request(request, handler, public_https_only=True) == "answer"
        handler.assert_awaited_once_with(request)

    async def test_the_session_s_middleware_refuses_http(self) -> None:
        async with aiohttp.ClientSession(**address_guard.guarded_session_kwargs(public_https_only=True)) as session:
            with pytest.raises(UnsafeAddressError):
                async with session.post("http://idp.example/token", data={"client_secret": "s"}):
                    pass

    async def test_an_allowed_host_on_a_private_address_is_refused(self, monkeypatch, allowed_hosts) -> None:
        allowed_hosts("wiki.corp.example")
        connector = address_guard.guarded_session_kwargs(allow_private=True, public_https_only=True)["connector"]
        resolver = connector._resolver
        answer = [{"hostname": "wiki.corp.example", "host": "10.0.0.7", "port": 443, "family": socket.AF_INET, "proto": 0, "flags": 0}]
        monkeypatch.setattr(resolver._resolver, "resolve", AsyncMock(return_value=answer))
        with pytest.raises(UnsafeAddressError):
            await resolver.resolve("wiki.corp.example", 443)
        await connector.close()

    async def test_an_allowed_host_s_ip_literal_is_refused(self, allowed_hosts) -> None:
        allowed_hosts("10.0.0.7")
        handler = AsyncMock()
        with pytest.raises(UnsafeAddressError):
            await address_guard._guard_request(self._request("https://10.0.0.7/token"), handler, public_https_only=True)
        handler.assert_not_awaited()



class TestHttpsOnly:
    """A session whose requests carry a secret (an OAuth client's): every request, a redirect too, is https. The
    address rule stays the deployment's: a self-hosted server on its network is still reached."""

    @pytest.mark.parametrize("url", ["http://idp.example/token", "http://10.0.0.5/token"])
    async def test_a_plain_http_request_is_refused_before_it_is_sent(self, url) -> None:
        handler = AsyncMock()
        with pytest.raises(UnsafeAddressError):
            await address_guard._guard_request(TestPublicHttpsOnly._request(url), handler, allow_private=True, https_only=True)
        handler.assert_not_awaited()

    async def test_an_https_request_to_the_deployment_s_network_is_sent(self) -> None:
        handler = AsyncMock(return_value="answer")
        request = TestPublicHttpsOnly._request("https://10.0.0.5/token")
        assert await address_guard._guard_request(request, handler, allow_private=True, https_only=True) == "answer"

    async def test_the_session_s_middleware_refuses_http(self) -> None:
        kwargs = address_guard.guarded_session_kwargs(allow_private=True, https_only=True)
        async with aiohttp.ClientSession(**kwargs) as session:
            with pytest.raises(UnsafeAddressError):
                async with session.post("http://idp.invalid/token", data={"client_secret": "s"}):
                    pass

class TestGuardedResolver:
    async def test_refuses_a_private_answer(self, monkeypatch) -> None:
        resolver = GuardedResolver()
        answer = [{"hostname": "x", "host": "10.0.0.1", "port": 80, "family": socket.AF_INET, "proto": 0, "flags": 0}]
        monkeypatch.setattr(resolver._resolver, "resolve", AsyncMock(return_value=answer))
        with pytest.raises(UnsafeAddressError):
            await resolver.resolve("x", 80)
        await resolver.close()

    async def test_passes_a_public_answer_through(self, monkeypatch) -> None:
        resolver = GuardedResolver()
        answer = [{"hostname": "x", "host": str(PUBLIC), "port": 80, "family": socket.AF_INET, "proto": 0, "flags": 0}]
        monkeypatch.setattr(resolver._resolver, "resolve", AsyncMock(return_value=answer))
        assert await resolver.resolve("x", 80) == answer
        with addresses_reached() as reached:
            await resolver.resolve("x", 80)
        assert reached.addresses == {str(PUBLIC)}
        await resolver.close()


class TestGuardedSession:
    @pytest.mark.parametrize("url", ["http://127.0.0.1:9/", "http://169.254.169.254/", "http://localhost:9/"])
    async def test_refuses_before_connecting(self, url) -> None:
        async with create_guarded_session() as session:
            with pytest.raises(UnsafeAddressError):
                async with session.get(url):
                    pass


async def _through_proxy(proxy_port: int, request: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    writer.write(request)
    await writer.drain()
    answer = await asyncio.wait_for(reader.read(), timeout=5)
    writer.close()
    return answer


class TestGuardProxy:
    @pytest.fixture
    async def site(self) -> AsyncIterator[tuple[int, list[bytes]]]:
        """A local server standing in for a website; records the raw requests it gets."""
        received: list[bytes] = []

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            received.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        yield server.sockets[0].getsockname()[1], received
        server.close()

    @pytest.fixture
    async def proxy_port(self) -> AsyncIterator[int]:
        proxy = await start_guard_proxy()
        yield proxy.sockets[0].getsockname()[1]
        proxy.close()

    @pytest.mark.parametrize("request_head", [
        "CONNECT 127.0.0.1:{port} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n",
        "GET http://127.0.0.1:{port}/secret HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n",
        "GET http://localhost:{port}/secret HTTP/1.1\r\nHost: localhost\r\n\r\n",
        "CONNECT 169.254.169.254:443 HTTP/1.1\r\n\r\n",
    ])
    async def test_refuses_an_internal_address_without_connecting(self, site, proxy_port, request_head) -> None:
        port, received = site
        answer = await _through_proxy(proxy_port, request_head.format(port=port).encode())
        assert answer.startswith(b"HTTP/1.1 403")
        assert received == []

    def test_all_connect_attempts_share_one_deadline(self, monkeypatch) -> None:
        async def never_answers(*_: object, **__: object) -> None:
            await asyncio.sleep(3600)

        monkeypatch.setattr(address_guard, "_PROXY_CONNECT_TIMEOUT", 0.2)
        monkeypatch.setattr(asyncio, "open_connection", never_answers)
        pin = PublicTarget("http", "public.example", 80, (PUBLIC, ipaddress.ip_address("93.184.215.15")))

        async def main() -> None:
            loop = asyncio.get_running_loop()
            started = loop.time()
            with pytest.raises(TimeoutError):
                await address_guard._connect_checked(pin)
            assert loop.time() - started == pytest.approx(0.2)

        run_on_virtual_time(main)

    async def test_relays_a_public_request_to_the_checked_address_only(self, site, proxy_port, monkeypatch) -> None:
        port, received = site
        # The check passed for public.example and pinned it; the local site stands in for that address.
        pin = PublicTarget("http", "public.example", port, (ipaddress.ip_address("127.0.0.1"),))
        monkeypatch.setattr(address_guard, "resolve_target", AsyncMock(return_value=pin))

        answer = await _through_proxy(
            proxy_port,
            b"GET http://public.example/page?q=1 HTTP/1.1\r\nHost: public.example\r\nProxy-Connection: keep-alive\r\n\r\n",
        )

        assert answer.endswith(b"ok")
        assert received[0].startswith(b"GET /page?q=1 HTTP/1.1\r\n")
        assert b"Connection: close" in received[0]
        assert b"Proxy-Connection" not in received[0]
