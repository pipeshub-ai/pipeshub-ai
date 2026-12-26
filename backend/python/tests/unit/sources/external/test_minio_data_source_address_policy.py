"""The MinIO data source applies the connection's address policy to every request.

A personal connection reaches public addresses only, also for an IP-literal endpoint and for a
redirect hop (aiohttp connects to a literal without asking the resolver, and follows redirects
itself). A team connection keeps the deployment rule. No real network beyond a local server: a
dial to the invented public address is sent to that server, every other dial is recorded and
refused.
"""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING

import pytest
from aiohttp import web

from app.connectors.sources.web import address_guard
from app.sources.client.minio.minio import MinIOAccessKeyConfig, MinIOClient
from app.sources.external.minio.minio import MinIODataSource
from app.utils.url_fetcher import PRIVATE_ADDRESS_SWITCH_ENV

if TYPE_CHECKING:
    from collections.abc import Iterator

_PUBLIC_IP = "93.184.216.34"
_PUBLIC_NAME = "minio.public.example"
_REAL_CONNECT = socket.socket.connect
_REAL_GAI = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _no_proxies(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
    # A team connection honours the operator allowlist; none is set here, so only the switch decides.
    monkeypatch.delenv(address_guard.ALLOWED_HOSTS_ENV, raising=False)
    address_guard._allowed_hosts.cache_clear()
    monkeypatch.setattr("urllib.request.getproxies", dict)
    # One attempt per call: botocore retries a failed connect with backoff.
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    yield
    address_guard._allowed_hosts.cache_clear()


@pytest.fixture
async def redirecting_server() -> object:
    """A local server that answers every request with a redirect to ``request.app['target']``."""

    async def handler(request: web.Request) -> web.Response:
        request.app["hits"].append(request.path)
        raise web.HTTPTemporaryRedirect(request.app["target"])

    app = web.Application()
    app["hits"] = []
    app["target"] = ""
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        yield app, port
    finally:
        await runner.cleanup()


class _Dials(list):
    """Every connect attempt. A dial to the public address goes to the local server on
    ``server_port`` (if set); every other dial is refused."""

    server_port: int | None = None


@pytest.fixture
def dials(monkeypatch: pytest.MonkeyPatch) -> _Dials:
    seen = _Dials()

    def connect(sock: socket.socket, address: object) -> None:
        seen.append(address)
        if seen.server_port is not None and isinstance(address, tuple) and address[0] == _PUBLIC_IP:
            return _REAL_CONNECT(sock, ("127.0.0.1", seen.server_port))
        raise ConnectionRefusedError("test: no real connection")

    monkeypatch.setattr(socket.socket, "connect", connect)
    return seen


@pytest.fixture
def public_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """``minio.public.example`` answers the public address; other names fail."""

    def gai(host: str, *args: object, **kwargs: object) -> list:
        if host == _PUBLIC_NAME:
            port = int(args[0] or 0) if args else 0
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_PUBLIC_IP, port))]
        return _REAL_GAI(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", gai)


def _data_source(endpoint: str, *, public_only: bool) -> MinIODataSource:
    config = MinIOAccessKeyConfig(
        access_key_id="ak", secret_access_key="sk", endpoint_url=endpoint, use_ssl=False, verify_ssl=False,
    )
    return MinIODataSource(MinIOClient.build_with_config(config, public_only=public_only))


def _dialled(dials: _Dials, ip: str) -> bool:
    return any(isinstance(a, tuple) and a[0] == ip for a in dials)


async def test_a_personal_data_call_to_a_private_literal_is_refused(dials: _Dials) -> None:
    result = await _data_source("http://10.0.0.7:9000", public_only=True).list_buckets()
    assert not result.success
    assert not _dialled(dials, "10.0.0.7")


@pytest.mark.parametrize("target", [
    "http://10.0.0.7:9000/", "http://169.254.169.254/latest/meta-data/", "http://[::ffff:10.0.0.7]/",
])
async def test_a_personal_data_call_redirected_to_a_private_literal_is_refused(
    dials: _Dials, public_name: None, redirecting_server: tuple, target: str,
) -> None:
    app, port = redirecting_server
    app["target"] = target
    dials.server_port = port
    result = await _data_source(f"http://{_PUBLIC_NAME}:9000", public_only=True).list_buckets()
    assert app["hits"], "the first request reached the public endpoint"
    assert not result.success
    assert [a for a in dials if a[0] != _PUBLIC_IP] == [], f"an inward address was dialled: {dials}"


async def test_a_team_data_call_keeps_the_deployment_rule(monkeypatch: pytest.MonkeyPatch, dials: _Dials) -> None:
    # Deployment allows private addresses: the team connection dials the literal (refused by the test).
    result = await _data_source("http://10.0.0.7:9000", public_only=False).list_buckets()
    assert not result.success
    assert _dialled(dials, "10.0.0.7")

    # Deployment blocks them: the same team connection is refused before any dial.
    dials.clear()
    monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, "true")
    result = await _data_source("http://10.0.0.7:9000", public_only=False).list_buckets()
    assert not result.success
    assert not _dialled(dials, "10.0.0.7")
