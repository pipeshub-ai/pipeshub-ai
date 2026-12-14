"""PIPESHUB_WEB_FETCH_VIA_PROXY: untrusted web fetches through the deployment's proxy."""

import ipaddress
import socket
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from app.utils import public_http, url_fetcher, web_fetch_proxy
from app.utils.public_http import PublicFetchLimits, PublicUrlFetcher, UnsafeUrlError
from app.utils.url_fetcher import BlockedAddressError, FetchResult
from app.utils.web_fetch_proxy import WebFetchProxy

PROXY = "http://proxy.corp.test:8080"
PUBLIC = "93.184.215.14"
_ENV = (
    "PIPESHUB_WEB_FETCH_VIA_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def proxied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_WEB_FETCH_VIA_PROXY", "true")
    monkeypatch.setenv("HTTPS_PROXY", PROXY)
    monkeypatch.setenv("HTTP_PROXY", PROXY)


def _answers(*addresses: str) -> list[tuple]:
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, 0)) for a in addresses]


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Every host resolves to PUBLIC unless the test sets another answer or a side effect."""
    resolve = MagicMock(return_value=_answers(PUBLIC))
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    return resolve


class TestHelper:
    def test_off_by_default_even_with_a_proxy(self, monkeypatch) -> None:
        monkeypatch.setenv("HTTPS_PROXY", PROXY)
        assert web_fetch_proxy.web_fetch_proxy("https://example.com/") is None
        assert web_fetch_proxy.proxy_hosts() == frozenset()

    def test_on_without_a_proxy_is_direct(self, monkeypatch) -> None:
        monkeypatch.setenv("PIPESHUB_WEB_FETCH_VIA_PROXY", "true")
        assert web_fetch_proxy.web_fetch_proxy("https://example.com/") is None

    def test_on_names_the_proxy_for_the_scheme(self, proxied) -> None:
        assert web_fetch_proxy.web_fetch_proxy("https://example.com/") == WebFetchProxy(PROXY, None)
        assert web_fetch_proxy.web_fetch_proxy("http://example.com/") == WebFetchProxy(PROXY, None)

    def test_no_proxy_is_honoured(self, proxied, monkeypatch) -> None:
        monkeypatch.setenv("NO_PROXY", "intranet.test")
        assert web_fetch_proxy.web_fetch_proxy("https://wiki.intranet.test/") is None
        assert web_fetch_proxy.web_fetch_proxy("https://example.com/") is not None

    def test_a_proxy_without_a_scheme_is_http(self, monkeypatch) -> None:
        monkeypatch.setenv("PIPESHUB_WEB_FETCH_VIA_PROXY", "1")
        monkeypatch.setenv("HTTPS_PROXY", "proxy.corp.test:3128")
        proxy = web_fetch_proxy.web_fetch_proxy("https://example.com/")
        assert proxy is not None and proxy.url == "http://proxy.corp.test:3128"

    @pytest.mark.parametrize(("envs", "expected"), [
        ({}, None),
        ({"CURL_CA_BUNDLE": "/c.pem"}, "/c.pem"),
        ({"REQUESTS_CA_BUNDLE": "/r.pem", "CURL_CA_BUNDLE": "/c.pem"}, "/r.pem"),
        ({"SSL_CERT_FILE": "/s.pem", "REQUESTS_CA_BUNDLE": "/r.pem"}, "/s.pem"),
    ])
    def test_ca_bundle_order(self, proxied, monkeypatch, envs, expected) -> None:
        for name, value in envs.items():
            monkeypatch.setenv(name, value)
        proxy = web_fetch_proxy.web_fetch_proxy("https://example.com/")
        assert proxy is not None and proxy.ca_file == expected
        assert proxy.verify == (expected or True)

    def test_proxy_hosts_are_the_configured_ones(self, proxied, monkeypatch) -> None:
        monkeypatch.setenv("all_proxy", "socks5://Other.Test:1080")
        assert web_fetch_proxy.proxy_hosts() == frozenset({"proxy.corp.test", "other.test"})


class TestFetchUrl:
    @pytest.fixture
    def runs(self, monkeypatch) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []

        def fake(url: str, **kwargs: Any) -> FetchResult:  # noqa: ANN401
            calls.append({"url": url, **kwargs})
            return FetchResult(200, "ok", b"ok", {}, url, "fake")

        monkeypatch.setattr(url_fetcher, "_run_strategies", fake)
        return calls

    def test_off_pins_the_checked_address(self, dns, runs) -> None:
        url_fetcher.fetch_url("https://example.com/")
        assert runs[0]["pin"].pinned_address == ipaddress.ip_address(PUBLIC)
        assert "proxy" not in runs[0]

    def test_on_goes_through_the_proxy_unpinned(self, dns, runs, proxied) -> None:
        url_fetcher.fetch_url("https://example.com/")
        assert runs[0]["pin"] is None
        assert runs[0]["proxy"] == WebFetchProxy(PROXY, None)

    def test_on_a_name_that_does_not_resolve_here_is_left_to_the_proxy(self, dns, runs, proxied) -> None:
        dns.side_effect = socket.gaierror("no such host")
        url_fetcher.fetch_url("https://only-the-proxy-knows.test/")
        assert runs[0]["proxy"] is not None

    @pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://169.254.169.254/latest", "http://localhost/"])
    def test_on_a_blocked_literal_or_name_is_still_refused(self, dns, runs, proxied, url) -> None:
        with pytest.raises(BlockedAddressError):
            url_fetcher.fetch_url(url)
        assert runs == []

    def test_on_a_name_resolving_here_to_a_private_address_is_refused(self, dns, runs, proxied) -> None:
        dns.return_value = _answers("10.0.0.7")
        with pytest.raises(url_fetcher.FetchError):
            url_fetcher.fetch_url("https://intranet.example/")
        assert runs == []

    def test_on_each_redirect_hop_is_checked(self, dns, proxied, monkeypatch) -> None:
        answers = iter([
            FetchResult(302, "", b"", {"Location": "http://10.0.0.7/admin"}, "https://example.com/", "fake"),
        ])
        monkeypatch.setattr(url_fetcher, "_run_strategies", lambda url, **_: next(answers))
        with pytest.raises(BlockedAddressError):
            url_fetcher.fetch_url("https://example.com/")


class _FakeCurlSession:
    made: list[dict[str, Any]] = []

    def __init__(self, **kwargs: Any) -> None:  # noqa: ANN401
        _FakeCurlSession.made.append(kwargs)

    def __enter__(self) -> "_FakeCurlSession":
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def get(self, url: str, **_: Any) -> Any:  # noqa: ANN401
        return MagicMock(status_code=200, text="ok", content=b"ok", headers={}, url=url, primary_ip="10.9.9.9")


class TestStrategies:
    def test_curl_cffi_sends_through_the_proxy(self, monkeypatch) -> None:
        curl_requests = pytest.importorskip("curl_cffi.requests")
        _FakeCurlSession.made.clear()
        monkeypatch.setattr(curl_requests, "Session", _FakeCurlSession)
        proxy = WebFetchProxy(PROXY, "/ca.pem")
        result = url_fetcher._try_curl_cffi(
            "https://example.com/", {}, 5, profiles=["chrome"], follow_redirects=False, proxy=proxy,
        )
        assert result is not None and result.status_code == 200
        made = _FakeCurlSession.made[0]
        assert made["proxy"] == PROXY and made["verify"] == "/ca.pem" and made["trust_env"] is False
        assert made["curl_options"] is None

    def test_requests_sends_through_the_proxy(self, monkeypatch) -> None:
        import requests

        seen: dict[str, Any] = {}

        def get(self: requests.Session, url: str, **_: Any) -> Any:  # noqa: ANN401
            seen.update(proxies=dict(self.proxies), verify=self.verify, trust_env=self.trust_env)
            return MagicMock(status_code=200, text="ok", content=b"ok", headers={}, url=url)

        monkeypatch.setattr(requests.Session, "get", get)
        result = url_fetcher._try_requests(
            "https://example.com/", {}, 5, follow_redirects=False, proxy=WebFetchProxy(PROXY, None),
        )
        assert result is not None
        assert seen == {"proxies": {"http": PROXY, "https": PROXY}, "verify": True, "trust_env": False}

    def test_cloudscraper_is_never_used_through_the_proxy(self) -> None:
        with pytest.raises(url_fetcher.FetchError, match="cloudscraper"):
            url_fetcher._run_strategies(
                "https://example.com/", headers=None, referer=None, timeout=5, max_retries=0,
                strategy="cloudscraper", profile=None, verbose=False, follow_redirects=False, pin=None,
                proxy=WebFetchProxy(PROXY, None),
            )


class TestPublicHttp:
    @pytest.fixture
    def clients(self, monkeypatch) -> list[dict[str, Any]]:
        made: list[dict[str, Any]] = []
        real = httpx.AsyncClient

        def record(**kwargs: Any) -> httpx.AsyncClient:  # noqa: ANN401
            made.append(dict(kwargs))
            # httpx would mount a real proxy transport over the test's; the kwargs are what is checked.
            kwargs.pop("proxy", None)
            return real(**kwargs)

        monkeypatch.setattr(public_http.httpx, "AsyncClient", record)
        return made

    @staticmethod
    def _fetcher(seen: list[httpx.Request]) -> PublicUrlFetcher:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, content=b"ok")

        return PublicUrlFetcher(transport=httpx.MockTransport(handler))

    async def test_off_connects_to_the_checked_address(self, dns, clients) -> None:
        seen: list[httpx.Request] = []
        await self._fetcher(seen).get("https://example.com/x", PublicFetchLimits(max_bytes=10))
        assert seen[0].url.host == PUBLIC
        assert "proxy" not in clients[0]

    async def test_on_sends_through_the_proxy_by_name(self, dns, clients, proxied) -> None:
        seen: list[httpx.Request] = []
        response = await self._fetcher(seen).get("https://example.com/x", PublicFetchLimits(max_bytes=10))
        assert response.content == b"ok"
        assert seen[0].url.host == "example.com"
        assert str(clients[0]["proxy"].url) == PROXY and clients[0]["trust_env"] is False
        assert clients[0]["proxy"].ssl_context is None and clients[0]["verify"] is True

    @pytest.mark.parametrize("proxy_url", ["http://proxy.corp.test:8080", "https://proxy.corp.test:8443"])
    async def test_on_a_real_client_is_built_for_either_proxy_scheme_with_a_ca_bundle(
        self, dns, proxied, monkeypatch, proxy_url,
    ) -> None:
        # No stand-in for httpx here: it refuses a proxy TLS context on an http:// proxy.
        import certifi

        monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
        monkeypatch.setenv("HTTPS_PROXY", proxy_url)
        built: list[httpx.AsyncClient] = []

        async def send(self: httpx.AsyncClient, request: httpx.Request, **_: Any) -> httpx.Response:  # noqa: ANN401
            built.append(self)
            return httpx.Response(200, content=b"ok", request=request)

        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        response = await PublicUrlFetcher().get("https://example.com/x", PublicFetchLimits(max_bytes=10))
        assert response.content == b"ok"
        assert len(built) == 1

    async def test_on_an_https_proxy_is_verified_with_the_ca_bundle(self, dns, clients, proxied, monkeypatch, tmp_path) -> None:
        import certifi

        bundle = tmp_path / "bundle.pem"
        bundle.write_text(open(certifi.where()).read())
        monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
        monkeypatch.setenv("HTTPS_PROXY", "https://proxy.corp.test:8443")
        await self._fetcher([]).get("https://example.com/x", PublicFetchLimits(max_bytes=10))
        proxy = clients[0]["proxy"]
        assert str(proxy.url) == "https://proxy.corp.test:8443"
        # The proxy's own certificate and the site's are checked against the same bundle.
        assert proxy.ssl_context is not None and proxy.ssl_context is clients[0]["verify"]

    async def test_on_a_private_answer_is_still_refused(self, dns, clients, proxied) -> None:
        dns.return_value = _answers("192.168.1.10")
        with pytest.raises(UnsafeUrlError):
            await self._fetcher([]).get("https://example.com/x", PublicFetchLimits(max_bytes=10))
        assert clients == []

    async def test_on_an_unresolvable_name_is_left_to_the_proxy(self, dns, clients, proxied) -> None:
        dns.side_effect = socket.gaierror("no such host")
        seen: list[httpx.Request] = []
        await self._fetcher(seen).get("https://only-the-proxy-knows.test/", PublicFetchLimits(max_bytes=10))
        assert seen[0].url.host == "only-the-proxy-knows.test"
