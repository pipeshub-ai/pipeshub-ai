"""Personal Azure Blob, Azure Files, MinIO and Nextcloud connectors reach public addresses only.

The address these four dial is typed by the person who creates the connector. A personal
connector never reaches a private-network, loopback, link-local or metadata address, whatever
PIPESHUB_BLOCK_PRIVATE_ADDRESSES says; a team connector (created by an admin) keeps the
deployment rule.

Pinned here, per client: address spellings, DNS answering a private address, DNS rebinding
(public for the check, private for the connection), a redirect hop to an inward address, the
strict default of each client, and that every connector derives the flag from its scope on
every path that builds the client. No real network: ``socket.connect`` is replaced and counted,
``getaddrinfo`` and aiohttp's resolver are replaced for invented names.
"""

from __future__ import annotations

import ast
import gzip
import logging
import socket
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from aiohttp import web
from azure.core.credentials import AzureNamedKeyCredential
from azure.storage.blob.aio import BlobClient
from azure.storage.fileshare.aio import ShareFileClient
from fastapi import HTTPException

from app.connectors.sources.web.address_guard import UnsafeAddressError
from app.sources.client.azure.azure_blob import (
    AzureBlobClient,
    AzureBlobConfigurationError,
    AzureBlobConnectionStringConfig,
    AzureBlobEntraIdConfig,
    AzureBlobRESTClient,
)
from app.sources.client.azure.azure_files import (
    AzureFilesAccountKeyConfig,
    AzureFilesClient,
    AzureFilesConfigurationError,
    AzureFilesConnectionStringConfig,
    AzureFilesEntraIdConfig,
    AzureFilesRESTClient,
)
from app.sources.client.azure.guarded_transport import guarded_transport
from app.sources.client.http.address_guard import AddressNotAllowedError
from app.sources.client.http.http_request import HTTPRequest
from app.sources.client.minio.minio import (
    MinIOAccessKeyConfig,
    MinIOClient,
    MinIORESTClientViaAccessKey,
)
from app.sources.client.nextcloud.nextcloud import (
    ALLOW_INSECURE_HTTP_ENV,
    NextcloudAddressNotAllowedError,
    NextcloudClient,
    NextcloudGuardedTransport,
    NextcloudRESTClientViaToken,
    NextcloudRESTClientViaUsernamePassword,
    NextcloudTokenConfig,
    NextcloudUsernamePasswordConfig,
)
from app.utils.url_fetcher import PRIVATE_ADDRESS_SWITCH_ENV

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.connectors.sources.nextcloud.connector import NextcloudConnector

_REAL_GAI = socket.getaddrinfo
_REAL_CONNECT = socket.socket.connect
_APP = Path(__file__).resolve().parents[3] / "app"

# Spellings a guard might miss. A personal connector opens no socket to any of them.
_FORMS = [
    "http://[fd00::7]",  # IPv6 ULA
    "http://[fd00:ec2::254]",  # AWS IPv6 metadata
    "http://[fe80::1]",  # IPv6 link-local
    "http://[::1]:8080",  # IPv6 loopback
    "http://[::ffff:10.0.0.7]",  # IPv4-mapped private
    "http://[::ffff:169.254.169.254]",  # IPv4-mapped metadata
    "http://[64:ff9b::a00:7]",  # NAT64 of 10.0.0.7
    "http://[2002:a00:7::1]",  # 6to4 carrying 10.0.0.7
    "http://167772167",  # decimal 10.0.0.7
    "http://0x0a000007",  # hex 10.0.0.7
    "http://012.0.0.07",  # octal 10.0.0.7
    "http://10.7",  # short form of 10.0.0.7
    "http://2852039166",  # decimal 169.254.169.254
    "http://0.0.0.0:8080",
    "http://[::]:8080",
    "http://127.0.0.1:9000",
    "http://169.254.169.254",
    "http://10.0.0.7:9000",
    "http://192.168.1.10",
    "http://172.16.0.5",
    "http://100.64.0.1",  # carrier-grade NAT
    "http://100.100.100.200",  # Alibaba metadata
    "http://10.0.0.7:22",  # alternate ports
    "http://10.0.0.7:6379",
    "http://metadata.google.internal",
    "http://nas.local",
    "http://foo.localhost",
    "http://localhost:9000",
    "http://LOCALHOST.",
]
# A userinfo prefix hides the real host from a naive reader. None of the clients accepts it.
_USERINFO_FORMS = [
    "http://public.example.com@10.0.0.7",
    "https://u:p@10.0.0.7:8443",
    "http://10.0.0.7#@public.example.com",
    "http://10.0.0.7\\@public.example.com",
]
_PRIVATE_ANSWERS = [
    ["10.0.0.7"],
    ["93.184.216.34", "10.0.0.7"],  # one private record among public ones
    ["fd00::7"],
    ["127.0.0.1"],
    ["169.254.169.254"],
]
_PUBLIC_IP = "93.184.216.34"
_BLOB_KEY = "a2V5a2V5a2V5"


@pytest.fixture(autouse=True)
def _deployment_allows_private(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment rule is at its loosest, so only the scope can be what refuses."""
    monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
    monkeypatch.setenv(ALLOW_INSECURE_HTTP_ENV, "true")
    monkeypatch.setattr("urllib.request.getproxies", dict)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def connects(monkeypatch: pytest.MonkeyPatch) -> list:
    """Every TCP connect attempt, all refused. The tests assert the list is empty."""
    seen: list = []

    def _connect(self: socket.socket, address: object) -> None:
        seen.append(address)
        raise ConnectionRefusedError("test: no real connection")

    def _connect_ex(self: socket.socket, address: object) -> int:
        seen.append(address)
        return 111

    monkeypatch.setattr(socket.socket, "connect", _connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _connect_ex)
    return seen


@pytest.fixture
async def public_site(monkeypatch: pytest.MonkeyPatch, connects: list) -> AsyncIterator[web.Application]:
    """A local server standing in for a storage host on the public address: the SDK's lookups of
    any name answer the public address, and a dial to it goes to this server. Every other dial is
    recorded in ``connects`` and refused. Set ``app[_HANDLER]`` to answer requests."""
    app = web.Application()
    app[_HITS] = []

    async def handle(request: web.Request) -> web.StreamResponse:
        app[_HITS].append(request.path)
        return await app[_HANDLER](request)

    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    port = runner.addresses[0][1]

    def connect(sock: socket.socket, address: object) -> None:
        if isinstance(address, tuple) and address[0] == _PUBLIC_IP:
            return _REAL_CONNECT(sock, ("127.0.0.1", port))
        connects.append(address)
        raise ConnectionRefusedError("test: no real connection")

    monkeypatch.setattr(socket.socket, "connect", connect)
    _fake_session_resolver(monkeypatch, _AnyName())
    try:
        yield app
    finally:
        await runner.cleanup()


class _AnyName(dict):
    def __missing__(self, key: str) -> str:
        return _PUBLIC_IP


_HITS = web.AppKey("hits", list)
_HANDLER = web.AppKey("handler", object)


def _sdk_file(kind: str) -> BlobClient | ShareFileClient:
    """A Blob or Files client for one file on the public storage host, sending through the
    personal connector's transport."""
    credential = AzureNamedKeyCredential("acct", _BLOB_KEY)
    if kind == "blob":
        return BlobClient(
            "http://acct.blob.example", "c", "x.txt", credential=credential, transport=guarded_transport(public_only=True),
            retry_total=0,
        )
    return ShareFileClient(
        "http://acct.file.example", "share", "x.txt", credential=credential, transport=guarded_transport(public_only=True),
        retry_total=0,
    )


def _answer(ip: str, port: int) -> tuple:
    if ":" in ip:
        return (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0))
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))


def _fake_dns(monkeypatch: pytest.MonkeyPatch, table: dict[str, list[list[str]]]) -> dict[str, int]:
    """``table[name]`` lists one answer per lookup; the last one repeats. Unknown names fail."""
    calls: dict[str, int] = {}

    def gai(host: str, *args: object, **kwargs: object) -> list:
        if host in table:
            n = calls.get(host, 0)
            calls[host] = n + 1
            answers = table[host][min(n, len(table[host]) - 1)]
            return [_answer(ip, int(args[0] or 0) if args else 0) for ip in answers]
        if any(c.isalpha() for c in str(host)) and not str(host).lower().startswith("0x") and host != "localhost":
            raise socket.gaierror(socket.EAI_NONAME, "test: no real DNS")
        return _REAL_GAI(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", gai)
    return calls


def _fake_session_resolver(monkeypatch: pytest.MonkeyPatch, table: dict[str, str]) -> list[str]:
    """aiohttp's own lookup (what an SDK's session performs at connect time). Returns the names asked."""
    asked: list[str] = []

    class _Resolver:
        async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict]:
            asked.append(host)
            ip = table[host]
            return [{
                "hostname": host, "host": ip, "port": port,
                "family": socket.AF_INET6 if ":" in ip else socket.AF_INET, "proto": 0, "flags": 0,
            }]

        async def close(self) -> None:
            return None

    monkeypatch.setattr("app.connectors.sources.web.address_guard.DefaultResolver", _Resolver)
    return asked


# ---------------------------------------------------------------------------
# builders: the same endpoint shape through each client's public entry points
# ---------------------------------------------------------------------------


def _blob_conn_string(endpoint: str) -> str:
    return f"DefaultEndpointsProtocol=http;AccountName=acct;AccountKey={_BLOB_KEY};BlobEndpoint={endpoint};"


def _files_conn_string(endpoint: str) -> str:
    return f"DefaultEndpointsProtocol=http;AccountName=acct;AccountKey={_BLOB_KEY};FileEndpoint={endpoint};"


def _blob_rest(endpoint: str, *, public_only: bool | None, entra: bool = False) -> AzureBlobRESTClient:
    config = (
        AzureBlobEntraIdConfig(accountUrl=endpoint, tenantId="t", clientId="c", clientSecret="s")
        if entra
        else AzureBlobConnectionStringConfig(azureBlobConnectionString=_blob_conn_string(endpoint))
    )
    return AzureBlobRESTClient(config) if public_only is None else AzureBlobRESTClient(config, public_only=public_only)


def _files_rest(endpoint: str, *, public_only: bool | None, entra: bool = False) -> AzureFilesRESTClient:
    config = (
        AzureFilesEntraIdConfig(accountUrl=endpoint, tenantId="t", clientId="c", clientSecret="s")
        if entra
        else AzureFilesConnectionStringConfig(connectionString=_files_conn_string(endpoint))
    )
    return AzureFilesRESTClient(config) if public_only is None else AzureFilesRESTClient(config, public_only=public_only)


async def _use_blob(endpoint: str, *, public_only: bool | None = None, entra: bool = False) -> None:
    client = _blob_rest(endpoint, public_only=public_only, entra=entra)
    try:
        svc = await client.get_async_blob_service_client()
        await svc.get_service_properties(retry_total=0, connection_timeout=1)
    finally:
        await client.close_async_client()


async def _use_files(endpoint: str, *, public_only: bool | None = None, entra: bool = False) -> None:
    client = _files_rest(endpoint, public_only=public_only, entra=entra)
    try:
        svc = await client.get_async_share_service_client()
        await svc.get_service_properties(retry_total=0, connection_timeout=1)
    finally:
        await client.close_async_client()


def _minio_service(endpoint: str) -> MagicMock:
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value={
        "auth": {"accessKey": "ak", "secretKey": "sk", "endpointUrl": endpoint, "useSsl": False},
    })
    return config_service


async def _build_minio(endpoint: str, **kwargs: object) -> MinIOClient:
    return await MinIOClient.build_from_services(logging.getLogger("test.minio"), _minio_service(endpoint), "m1", **kwargs)


async def _use_minio(endpoint: str, **kwargs: object) -> None:
    """Build the way the connector does, then ask for the S3 client the way every call does."""
    client = await _build_minio(endpoint, **kwargs)
    async with await client.get_s3_client() as s3:
        await s3.list_buckets()


async def _use_nextcloud(base_url: str, **kwargs: object) -> None:
    client = NextcloudRESTClientViaUsernamePassword(base_url, "user", "app-password", **kwargs)  # type: ignore[arg-type]
    http = await client._ensure_client()
    try:
        await http.get(f"{client.get_base_url()}/ocs/v1.php/cloud/user")
    finally:
        await http.aclose()


async def _use_nextcloud_token(base_url: str, **kwargs: object) -> None:
    """The bearer-token client: its first request, the way the data source sends one."""
    client = NextcloudRESTClientViaToken(base_url, "bearer-token", **kwargs)  # type: ignore[arg-type]
    try:
        await client.execute(HTTPRequest(url=f"{base_url.rstrip('/')}/ocs/v1.php/cloud/user", method="GET"))
    finally:
        if client.client is not None:
            await client.client.aclose()


def _https(endpoint: str) -> str:
    """The Azure SDK refuses a token credential over http before any address check, so the Entra
    cases use https: only then do they test the address guard."""
    return endpoint.replace("http://", "https://", 1)


_REFUSED = (
    ValueError,
    AddressNotAllowedError,
    NextcloudAddressNotAllowedError,
    AzureBlobConfigurationError,
    AzureFilesConfigurationError,
    UnsafeAddressError,
    httpx.InvalidURL,
)

# Each user: (name, callable taking the endpoint, extra kwargs for a personal connector)
_PERSONAL_USERS = {
    "blob": _use_blob,
    "blob-entra": lambda e: _use_blob(_https(e), entra=True),
    "files": _use_files,
    "files-entra": lambda e: _use_files(_https(e), entra=True),
    "minio": _use_minio,
    "nextcloud": _use_nextcloud,
    "nextcloud-token": _use_nextcloud_token,
}


# ---------------------------------------------------------------------------
# personal scope: refused, no socket, on every spelling
# ---------------------------------------------------------------------------


class TestAnInwardAddressOpensNoSocket:
    @pytest.mark.parametrize("form", _FORMS + _USERINFO_FORMS)
    @pytest.mark.parametrize("user", sorted(_PERSONAL_USERS))
    async def test_an_address_spelling_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, connects: list, user: str, form: str
    ) -> None:
        _fake_dns(monkeypatch, {})
        # httpx reads "\\@" as the end of the userinfo, so the host is the public name after it and
        # the request fails at the lookup; the invariant is the same: no socket to an inward address.
        expected = (*_REFUSED, httpx.TransportError) if "\\" in form else _REFUSED
        with pytest.raises(expected):
            await _PERSONAL_USERS[user](form)
        assert connects == [], f"a connect to an inward address was attempted: {connects}"

    @pytest.mark.parametrize("answers", _PRIVATE_ANSWERS)
    @pytest.mark.parametrize("user", sorted(_PERSONAL_USERS))
    async def test_a_name_answering_a_private_address_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, connects: list, user: str, answers: list[str]
    ) -> None:
        _fake_dns(monkeypatch, {"files.attacker.example": [answers]})
        with pytest.raises(_REFUSED):
            await _PERSONAL_USERS[user]("https://files.attacker.example")
        assert connects == [], f"a connect to an inward address was attempted: {connects}"

    @pytest.mark.parametrize("user", sorted(_PERSONAL_USERS))
    async def test_a_deployment_that_allows_private_addresses_does_not_widen_a_personal_connector(
        self, monkeypatch: pytest.MonkeyPatch, connects: list, user: str
    ) -> None:
        # The autouse fixture already clears the switch; set it off explicitly to say what is meant.
        monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, "false")
        _fake_dns(monkeypatch, {})
        with pytest.raises(_REFUSED):
            await _PERSONAL_USERS[user]("http://10.0.0.7:9000")
        assert connects == []


class TestRebindingAndRedirects:
    """The SDK and the HTTP client connect by themselves, so a hostname check is not enough."""

    @pytest.mark.parametrize("kind", ["blob", "files"])
    async def test_an_azure_name_that_answers_privately_at_connect_time_is_not_dialled(
        self, monkeypatch: pytest.MonkeyPatch, connects: list, kind: str
    ) -> None:
        # The pre-check sees a public answer; the SDK's own lookup then gets a private one.
        _fake_dns(monkeypatch, {"acct.rebind.example": [[_PUBLIC_IP]]})
        asked = _fake_session_resolver(monkeypatch, {"acct.rebind.example": "10.0.0.7"})
        use = _use_blob if kind == "blob" else _use_files
        with pytest.raises(Exception) as refused:
            await use("https://acct.rebind.example")
        assert asked == ["acct.rebind.example"], "the SDK's lookup went through the guarded resolver"
        assert "10.0.0.7" not in [a[0] for a in connects]
        assert connects == []
        assert "not a public address" in str(refused.value) or "public" in repr(refused.value).lower()

    @pytest.mark.parametrize("target", [
        "http://10.0.0.7/x", "http://127.0.0.1:8080/", "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:10.0.0.7]/", "http://[fd00::7]/", "http://0x0a000007/",
    ])
    async def test_the_azure_session_refuses_an_inward_literal(
        self, connects: list, target: str
    ) -> None:
        # The session the SDK sends every request through, redirect hops included, given the
        # address directly. An SDK redirect is driven end to end in the next test.
        transport = guarded_transport(public_only=True)
        try:
            with pytest.raises(UnsafeAddressError):
                await transport.session.request("GET", target, allow_redirects=False)
        finally:
            await transport.session.close()
        assert connects == []

    @pytest.mark.parametrize("target", ["http://10.0.0.7/x", "http://169.254.169.254/latest/meta-data/"])
    @pytest.mark.parametrize("kind", ["blob", "files"])
    async def test_an_azure_sdk_redirect_to_an_inward_literal_is_refused(
        self, public_site: web.Application, connects: list, kind: str, target: str
    ) -> None:
        async def redirect(request: web.Request) -> web.Response:
            raise web.HTTPTemporaryRedirect(target)

        public_site[_HANDLER] = redirect
        async with _sdk_file(kind) as client:
            with pytest.raises(Exception) as refused:  # the SDK wraps the guard's error
                await (client.get_file_properties if kind == "files" else client.get_blob_properties)()
        assert public_site[_HITS], "the first request reached the storage host"
        assert "not a public address" in repr(refused.value) or "not a public address" in str(refused.value.__cause__)
        assert connects == [], f"the redirect hop was dialled: {connects}"

    @pytest.mark.parametrize("target", [
        "http://10.0.0.7/ocs", "http://127.0.0.1:8080/", "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:10.0.0.7]/",
    ])
    async def test_a_nextcloud_redirect_to_another_origin_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, connects: list, target: str
    ) -> None:
        _fake_dns(monkeypatch, {"cloud.public.example": [[_PUBLIC_IP]]})
        hops: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hops.append(str(request.url))
            return httpx.Response(302, headers={"Location": target}, request=request)

        transport = NextcloudGuardedTransport(
            "https://cloud.public.example", allow_private=False, inner=httpx.MockTransport(handler), public_only=True,
        )
        async with httpx.AsyncClient(transport=transport, follow_redirects=True, trust_env=False) as http:
            with pytest.raises(NextcloudAddressNotAllowedError, match="public address"):
                await http.get("https://cloud.public.example/ocs")
        assert len(hops) == 1, "the redirect was not followed"
        assert connects == []

    async def test_a_minio_name_is_checked_by_a_resolver_that_refuses_non_public_answers(
        self, monkeypatch: pytest.MonkeyPatch, connects: list
    ) -> None:
        # The pre-check passes (public), the session's lookup says private: the resolver refuses.
        _fake_dns(monkeypatch, {"minio.rebind.example": [[_PUBLIC_IP]]})
        asked = _fake_session_resolver(monkeypatch, {"minio.rebind.example": "10.0.0.7"})
        with pytest.raises(Exception):  # noqa: B017 - botocore wraps the guard's error
            await _use_minio("http://minio.rebind.example:9000")
        assert asked, "the lookup went through the guarded resolver"
        assert connects == []


class TestPublicAddressesStillWork:
    """Positive control: the guard refuses by address, not wholesale."""

    async def test_a_public_address_is_dialled_by_every_client(
        self, monkeypatch: pytest.MonkeyPatch, connects: list
    ) -> None:
        _fake_dns(monkeypatch, {"storage.example.com": [[_PUBLIC_IP]]})
        for name, user in _PERSONAL_USERS.items():
            if name.endswith("-entra"):
                continue  # the first request goes to the identity provider, not the storage host
            connects.clear()
            with pytest.raises(Exception):  # noqa: B017 - the refused connect surfaces however the client wraps it
                await user("https://storage.example.com")
            assert [a for a in connects if a[0] == _PUBLIC_IP], f"{name} never tried the public address"


class TestAzureDownloadsAreDecodedOnce:
    """The SDK decodes a gzip-encoded body itself, as with azure-core's own transport."""

    @pytest.mark.parametrize("kind", ["blob", "files"])
    async def test_a_gzip_encoded_download_returns_the_stored_bytes(
        self, public_site: web.Application, kind: str
    ) -> None:
        payload = b"stored bytes " * 100
        body = gzip.compress(payload)

        async def download(request: web.Request) -> web.Response:
            return web.Response(status=206, body=body, headers={
                "Content-Encoding": "gzip",
                "Content-Range": f"bytes 0-{len(body) - 1}/{len(body)}",
                "ETag": '"0x1"',
                "Last-Modified": "Mon, 01 Jan 2024 00:00:00 GMT",
                "x-ms-type": "File",
                "x-ms-blob-type": "BlockBlob",
            })

        public_site[_HANDLER] = download
        async with _sdk_file(kind) as client:
            downloader = await (client.download_blob() if kind == "blob" else client.download_file())
            got = b"".join([chunk async for chunk in downloader.chunks()])
        assert got == payload


# ---------------------------------------------------------------------------
# team scope: unchanged
# ---------------------------------------------------------------------------


class TestTeamKeepsTheDeploymentRule:
    @pytest.mark.parametrize("user", ["blob", "files", "minio", "nextcloud", "nextcloud-token"])
    async def test_a_team_connector_reaches_a_lan_host(
        self, monkeypatch: pytest.MonkeyPatch, connects: list, user: str
    ) -> None:
        _fake_dns(monkeypatch, {})
        team = {
            "blob": lambda e: _use_blob(e, public_only=False),
            "files": lambda e: _use_files(e, public_only=False),
            "minio": lambda e: _use_minio(e, public_only=False),
            "nextcloud": lambda e: _use_nextcloud(e, public_only=False),
            "nextcloud-token": lambda e: _use_nextcloud_token(e, public_only=False),
        }[user]
        with pytest.raises(Exception):  # noqa: B017 - the connect is refused by the test
            await team("http://10.0.0.7:9000")
        assert connects and connects[0][0] == "10.0.0.7", "a team connector still reaches a LAN host"

    @pytest.mark.parametrize("user", ["blob", "files", "minio", "nextcloud", "nextcloud-token"])
    async def test_a_team_connector_is_refused_when_the_deployment_blocks_private_addresses(
        self, monkeypatch: pytest.MonkeyPatch, connects: list, user: str
    ) -> None:
        monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, "true")
        _fake_dns(monkeypatch, {})
        team = {
            "blob": lambda e: _use_blob(e, public_only=False),
            "files": lambda e: _use_files(e, public_only=False),
            "minio": lambda e: _use_minio(e, public_only=False),
            "nextcloud": lambda e: _use_nextcloud(e, public_only=False),
            "nextcloud-token": lambda e: _use_nextcloud_token(e, public_only=False),
        }[user]
        with pytest.raises(_REFUSED):
            await team("http://10.0.0.7:9000")
        assert connects == []

    @pytest.mark.parametrize("form", ["http://127.0.0.1:9000", "http://169.254.169.254", "http://[::1]:9000", "http://0.0.0.0:9000"])
    @pytest.mark.parametrize("user", ["blob", "files", "minio", "nextcloud", "nextcloud-token"])
    async def test_a_team_connector_never_reaches_loopback_or_metadata(
        self, monkeypatch: pytest.MonkeyPatch, connects: list, user: str, form: str
    ) -> None:
        _fake_dns(monkeypatch, {})
        team = {
            "blob": lambda e: _use_blob(e, public_only=False),
            "files": lambda e: _use_files(e, public_only=False),
            "minio": lambda e: _use_minio(e, public_only=False),
            "nextcloud": lambda e: _use_nextcloud(e, public_only=False),
            "nextcloud-token": lambda e: _use_nextcloud_token(e, public_only=False),
        }[user]
        with pytest.raises(_REFUSED):
            await team(form)
        assert connects == []


# ---------------------------------------------------------------------------
# strict by default, and the flag is carried by every builder
# ---------------------------------------------------------------------------


class TestEveryClientIsStrictByDefault:
    def test_the_azure_blob_client_refuses_private_hosts_unless_told_otherwise(self) -> None:
        cs = _blob_conn_string("https://acct.blob.core.windows.net")
        assert AzureBlobRESTClient(AzureBlobConnectionStringConfig(cs)).public_only is True
        assert AzureBlobClient.build_with_connection_string(cs).get_client().public_only is True
        assert AzureBlobClient.build_with_connection_string(cs, public_only=False).get_client().public_only is False

    def test_the_azure_files_client_refuses_private_hosts_unless_told_otherwise(self) -> None:
        cs = _files_conn_string("https://acct.file.core.windows.net")
        assert AzureFilesRESTClient(AzureFilesConnectionStringConfig(cs)).public_only is True
        assert AzureFilesClient.build_with_connection_string(cs).get_client().public_only is True
        assert AzureFilesClient.build_with_account_key("acct", _BLOB_KEY).get_client().public_only is True
        config = AzureFilesAccountKeyConfig(accountName="acct", accountKey=_BLOB_KEY)
        assert AzureFilesClient.build_with_account_key_config(config, public_only=False).get_client().public_only is False

    def test_the_minio_client_refuses_private_hosts_unless_told_otherwise(self) -> None:
        assert MinIORESTClientViaAccessKey("k", "s", "https://m.example.com").public_only is True
        config = MinIOAccessKeyConfig("k", "s", "https://m.example.com")
        assert MinIOClient.build_with_config(config).get_client().public_only is True
        assert MinIOClient.build_with_config(config, public_only=False).get_client().public_only is False

    def test_the_nextcloud_client_refuses_private_hosts_unless_told_otherwise(self) -> None:
        assert NextcloudRESTClientViaUsernamePassword("https://c.example.com", "u", "p").public_only is True
        assert NextcloudRESTClientViaToken("https://c.example.com", "t").public_only is True
        assert NextcloudRESTClientViaToken("https://c.example.com", "t", public_only=False).public_only is False
        token = NextcloudTokenConfig("https://c.example.com", "t")
        assert NextcloudClient.build_with_config(token).get_client().public_only is True
        assert NextcloudClient.build_with_config(token, public_only=False).get_client().public_only is False
        config = NextcloudUsernamePasswordConfig("https://c.example.com", "u", "p")
        assert NextcloudClient.build_with_config(config).get_client().public_only is True
        assert NextcloudClient.build_with_config(config, public_only=False).get_client().public_only is False

    @pytest.mark.parametrize("builder", ["blob", "files"])
    async def test_build_from_services_carries_the_flag_to_the_client(self, builder: str) -> None:
        config_service = MagicMock()
        config_service.get_config = AsyncMock(return_value={"auth": {
            "authType": "ENTRA_ID", "accountUrl": "https://acct.blob.core.windows.net",
            "tenantId": "t", "clientId": "c", "clientSecret": "s",
        }})
        cls = AzureBlobClient if builder == "blob" else AzureFilesClient
        log = logging.getLogger("test.azure")
        assert (await cls.build_from_services(log, config_service, "x")).get_client().public_only is True
        assert (await cls.build_from_services(log, config_service, "x", public_only=False)).get_client().public_only is False


# ---------------------------------------------------------------------------
# every connector derives the flag from its scope, on every path that builds the client
# ---------------------------------------------------------------------------

_CONNECTORS = _APP / "connectors" / "sources"
_CLIENT_BUILDERS = {
    "AzureBlobClient": {"build_from_services"},
    "AzureFilesClient": {"build_from_services"},
    "MinIOClient": {"build_from_services"},
}


def _client_builds(path: Path) -> list[tuple[str, ast.Call]]:
    """Calls in a connector module that build one of the four clients or check their endpoint."""
    builds = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in _CLIENT_BUILDERS:
            if func.attr in _CLIENT_BUILDERS[func.value.id]:
                builds.append((f"{path.name}:{node.lineno} {func.value.id}.{func.attr}", node))
        elif isinstance(func, ast.Name) and func.id in {"NextcloudRESTClientViaUsernamePassword", "check_endpoint_address"}:
            builds.append((f"{path.name}:{node.lineno} {func.id}", node))
    return builds


def _calls_missing_the_flag(path: Path) -> list[str]:
    """Calls that build one of the four clients without ``public_only=``."""
    return [where for where, node in _client_builds(path) if not any(k.arg == "public_only" for k in node.keywords)]


_SCOPE_RULE = "public_only_for_scope(self.scope)"


def _scope_helpers(path: Path) -> set[str]:
    """``self.<name>()`` calls that stand for the scope rule: methods whose whole body returns it."""
    helpers = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.FunctionDef):
            body = [b for b in node.body if not (isinstance(b, ast.Expr) and isinstance(b.value, ast.Constant))]
            if (
                len(body) == 1
                and isinstance(body[0], ast.Return)
                and body[0].value is not None
                and ast.unparse(body[0].value) == _SCOPE_RULE
            ):
                helpers.add(f"self.{node.name}()")
    return helpers


class TestEveryConnectorPassesItsScope:
    @pytest.mark.parametrize("name", ["azure_blob", "azure_files", "minio", "nextcloud"])
    def test_no_call_builds_the_client_without_the_flag(self, name: str) -> None:
        assert _calls_missing_the_flag(_CONNECTORS / name / "connector.py") == []

    @pytest.mark.parametrize("name", ["azure_blob", "azure_files", "minio", "nextcloud"])
    def test_the_flag_comes_from_the_connector_scope(self, name: str) -> None:
        path = _CONNECTORS / name / "connector.py"
        allowed = {_SCOPE_RULE} | _scope_helpers(path)
        builds = _client_builds(path)
        assert builds, f"{name}: no client build found"
        for where, node in builds:
            values = [ast.unparse(k.value) for k in node.keywords if k.arg == "public_only"]
            assert values and values[0] in allowed, f"{where}: public_only must be the connector's scope rule, got {values}"

    @pytest.mark.parametrize("scope", ["personal", "team"])
    async def test_minio_passes_the_scope_to_every_build(self, scope: str) -> None:
        from app.connectors.sources.minio.connector import MinIOConnector

        config_service = _minio_service("https://minio.example.com")
        connector = MinIOConnector(
            logging.getLogger("test.minio"), MagicMock(), MagicMock(), config_service, "m1", scope, "u1",
        )
        expected = scope != "team"
        with patch("app.connectors.sources.minio.connector.MinIOClient.build_from_services", new=AsyncMock(return_value=MagicMock())) as build, \
                patch("app.connectors.sources.minio.connector.check_endpoint_address", new=AsyncMock()) as check, \
                patch("app.connectors.sources.minio.connector.load_connector_filters", new=AsyncMock(return_value=(None, None))):
            await connector.init()
            await connector._build_data_source()
        assert [c.kwargs["public_only"] for c in build.await_args_list] == [expected, expected]
        assert check.await_args.kwargs["public_only"] is expected

    @pytest.mark.parametrize("scope", ["personal", "team"])
    async def test_nextcloud_passes_the_scope(self, scope: str) -> None:
        from app.connectors.sources.nextcloud.connector import NextcloudConnector

        config_service = MagicMock()
        config_service.get_config = AsyncMock(return_value={"auth": {
            "authType": "BASIC_AUTH", "baseUrl": "https://cloud.example.com", "username": "u", "password": "p",
        }})
        with patch("app.connectors.sources.nextcloud.connector.NextcloudApp"):
            connector = NextcloudConnector(
                logging.getLogger("test.nextcloud"), MagicMock(), MagicMock(), config_service, "n1", scope, "u1",
            )
        with patch("app.connectors.sources.nextcloud.connector.NextcloudRESTClientViaUsernamePassword") as client, \
                patch.object(NextcloudConnector, "_read_current_user", new=AsyncMock(return_value=("u", None))):
            await connector.init()
        assert client.call_args.kwargs["public_only"] is (scope != "team")

    @pytest.mark.parametrize("scope", ["personal", "team"])
    @pytest.mark.parametrize("which", ["azure_blob", "azure_files"])
    async def test_azure_passes_the_scope(self, scope: str, which: str) -> None:
        config_service = MagicMock()
        if which == "azure_blob":
            from app.connectors.sources.azure_blob.connector import (
                AzureBlobConnector as Connector,
            )

            auth = {"authType": "CONNECTION_STRING", "azureBlobConnectionString": _blob_conn_string("https://a.blob.core.windows.net")}
            target, app_patch = "app.connectors.sources.azure_blob.connector.AzureBlobClient.build_from_services", "AzureBlobApp"
        else:
            from app.connectors.sources.azure_files.connector import (
                AzureFilesConnector as Connector,
            )

            auth = {"authType": "CONNECTION_STRING", "connectionString": _files_conn_string("https://a.file.core.windows.net")}
            target, app_patch = "app.connectors.sources.azure_files.connector.AzureFilesClient.build_from_services", "AzureFilesApp"
        config_service.get_config = AsyncMock(return_value={"auth": auth})
        module = Connector.__module__
        with patch(f"{module}.{app_patch}"):
            connector = Connector(
                logging.getLogger("test.azure"), MagicMock(), MagicMock(), config_service, "a1", scope, "u1",
            )
        with patch(target, new=AsyncMock(side_effect=RuntimeError("stop after the build call"))) as build, \
                patch.object(Connector, "_load_creator_email", new=AsyncMock(), create=True), \
                patch.object(Connector, "_notify_error", new=AsyncMock(), create=True), \
                patch.object(Connector, "_notify_problem", new=AsyncMock(), create=True):
            await connector.init()
        assert build.await_args.kwargs["public_only"] is (scope != "team")


class TestNextcloudSaysWhyItsAddressWasRefused:
    """Saving checks only what the URL itself shows; its name is looked up when the connector starts, so that is where
    the person learns that the name leads to an address it may not reach."""

    @staticmethod
    def _connector() -> NextcloudConnector:
        from app.connectors.sources.nextcloud.connector import NextcloudConnector

        config_service = MagicMock()
        config_service.get_config = AsyncMock(return_value={"auth": {
            "authType": "BASIC_AUTH", "baseUrl": "https://cloud.corp.example", "username": "u", "password": "p",
        }})
        with patch("app.connectors.sources.nextcloud.connector.NextcloudApp"):
            connector = NextcloudConnector(
                logging.getLogger("test.nextcloud"), MagicMock(), MagicMock(), config_service, "n1", "personal", "u1",
            )
        connector.notify = AsyncMock()
        return connector

    async def _told(self, monkeypatch: pytest.MonkeyPatch, answer: list[str] | None) -> tuple[int, str]:
        """The status and the text of turning the connector on while its server's name has this answer (None: no such name)."""
        from app.connectors.api.router import _raise_setup_failure

        _fake_dns(monkeypatch, {"cloud.corp.example": [answer]} if answer else {})
        connector = self._connector()
        with pytest.raises(Exception) as failure:  # the route maps whatever starting raises
            await connector.init()
            await connector.test_connection_and_access()
        with pytest.raises(HTTPException) as told:
            _raise_setup_failure(failure.value, connector, logging.getLogger("test.nextcloud"), "n1")
        return told.value.status_code, told.value.detail

    @pytest.mark.parametrize("answer", _PRIVATE_ANSWERS, ids=str)
    async def test_the_reason_is_the_address_not_the_password(
        self, monkeypatch: pytest.MonkeyPatch, connects: list, answer: list[str]
    ) -> None:
        status, text = await self._told(monkeypatch, answer)

        assert status == 400
        assert "it must be a public address" in text and "Check the server URL" in text
        assert "password" not in text, "the password was never tried"
        assert "team connector" not in text, "Nextcloud has personal connectors only"
        assert connects == []

    async def test_a_name_that_does_not_exist_reads_like_a_private_one(self, monkeypatch: pytest.MonkeyPatch, connects: list) -> None:
        """Any user can create a personal connector: told apart, the two would list the names of the internal network."""
        assert await self._told(monkeypatch, None) == await self._told(monkeypatch, ["10.0.0.7"])

    async def test_a_public_server_that_does_not_answer_is_still_a_connection_problem(
        self, monkeypatch: pytest.MonkeyPatch, connects: list
    ) -> None:
        _status, text = await self._told(monkeypatch, [_PUBLIC_IP])

        assert "Check the server URL, user name and app password" in text
        assert connects, "the control: the public address was dialled"

    async def test_a_connector_already_set_up_is_told_by_its_next_sync(self, monkeypatch: pytest.MonkeyPatch, connects: list) -> None:
        _fake_dns(monkeypatch, {"cloud.corp.example": [["10.0.0.7"]]})
        connector = self._connector()
        assert await connector.init() is True, "raised here, a start in the background would end before the sync that tells the person"
        with patch("app.connectors.sources.nextcloud.connector.load_connector_filters", new=AsyncMock(return_value=(MagicMock(), MagicMock()))), \
                patch.object(connector, "_get_date_filters", return_value=(None, None)), \
                pytest.raises(Exception, match="it must be a public address"):
            await connector.run_sync()

        assert "it must be a public address" in connector.notify.await_args.kwargs["message"]
        assert connects == []

    @pytest.mark.parametrize("cursor", [None, {"cursor": "7", "last_full_sync_ms": 4102444800000}], ids=["full", "incremental"])
    async def test_a_connector_that_already_read_its_user_is_told_too(
        self, monkeypatch: pytest.MonkeyPatch, connects: list, cursor: dict | None
    ) -> None:
        """The signed-in user is kept once read, so here the file listing or the activity request is what is refused."""
        _fake_dns(monkeypatch, {"cloud.corp.example": [["10.0.0.7"]]})
        connector = self._connector()
        assert await connector.init() is True
        connector.current_user_id, connector.current_user_email = "u", "u@example.com"
        connector.activity_sync_point = MagicMock(read_sync_point=AsyncMock(return_value=cursor), update_sync_point=AsyncMock())
        group = MagicMock(external_group_id="u")
        connector.data_entities_processor = MagicMock(
            org_id="org-1", get_record_group_by_external_id=AsyncMock(return_value=group), on_new_record_groups=AsyncMock(),
        )
        connector._link_creator_to_app = AsyncMock()
        connector._newest_activity_id = AsyncMock(return_value="7")
        incremental = AsyncMock(wraps=connector._run_incremental_sync_internal)
        with patch("app.connectors.sources.nextcloud.connector.load_connector_filters", new=AsyncMock(return_value=(MagicMock(), MagicMock()))), \
                patch.object(connector, "_get_date_filters", return_value=(None, None)), \
                patch.object(connector, "_run_incremental_sync_internal", new=incremental), \
                pytest.raises(Exception, match="it must be a public address"):
            await connector.run_sync()

        assert incremental.await_count == (1 if cursor else 0), "the scenario did not happen"
        message = connector.notify.await_args.kwargs["message"]
        assert "it must be a public address" in message and message.endswith("Check the server URL.")
        assert connects == []


class TestNextcloudBearerClientFromServices:
    @pytest.mark.parametrize("flag", [True, False])
    async def test_build_from_services_carries_the_flag_to_both_auth_types(self, flag: bool) -> None:
        for auth in (
            {"authType": "BEARER_TOKEN", "bearerToken": "t"},
            {"authType": "BASIC_AUTH", "username": "u", "password": "p"},
        ):
            config_service = MagicMock()
            config_service.get_config = AsyncMock(return_value={"auth": auth, "baseUrl": "https://c.example.com"})
            built = await NextcloudClient.build_from_services(
                logging.getLogger("test.nextcloud"), config_service, public_only=flag,
            )
            assert built.get_client().public_only is flag

    async def test_a_default_build_from_services_refuses_private_hosts(self) -> None:
        config_service = MagicMock()
        config_service.get_config = AsyncMock(return_value={
            "auth": {"authType": "BEARER_TOKEN", "bearerToken": "t"}, "baseUrl": "https://c.example.com",
        })
        built = await NextcloudClient.build_from_services(logging.getLogger("test.nextcloud"), config_service)
        assert built.get_client().public_only is True


class TestAFailedBuildReleasesTheGuardedSession:
    """The guarded transport opens an aiohttp session before the SDK client exists; a client that
    cannot be built (a malformed URL or connection string) must not leave it open."""

    @pytest.mark.parametrize(
        ("kind", "value"),
        [
            ("blob-entra", "https://"),
            ("blob-entra", "not a url"),
            ("files-entra", "https://"),
            ("files-entra", "not a url"),
            ("blob-conn", "garbage"),
            ("blob-conn", "AccountName=acct;AccountKey=a2V5"),
            ("files-conn", "garbage"),
            ("files-conn", "AccountName=acct;AccountKey=a2V5"),
            ("blob-conn", "DefaultEndpointsProtocol=https;AccountName=acct;AccountKey=a2V5;BlobEndpoint=::not a url::;"),
            ("files-conn", "DefaultEndpointsProtocol=https;AccountName=acct;AccountKey=a2V5;FileEndpoint=::not a url::;"),
        ],
    )
    async def test_no_session_is_left_open(
        self, monkeypatch: pytest.MonkeyPatch, kind: str, value: str
    ) -> None:
        from app.sources.client.azure import azure_blob, azure_files, guarded_transport

        made: list = []
        real = guarded_transport.guarded_transport

        def spy(**kwargs: object) -> object:
            transport = real(**kwargs)
            made.append(transport.session)
            return transport

        monkeypatch.setattr(azure_blob, "guarded_transport", spy)
        monkeypatch.setattr(azure_files, "guarded_transport", spy)
        _fake_dns(monkeypatch, {})
        if kind == "blob-conn":
            rest = AzureBlobRESTClient(AzureBlobConnectionStringConfig(azureBlobConnectionString=value))
            build = rest.get_async_blob_service_client
        elif kind == "blob-entra":
            rest = AzureBlobRESTClient(AzureBlobEntraIdConfig(accountUrl=value, tenantId="t", clientId="c", clientSecret="s"))
            build = rest.get_async_blob_service_client
        elif kind == "files-conn":
            rest = AzureFilesRESTClient(AzureFilesConnectionStringConfig(connectionString=value, shareName="s"))
            build = rest.get_async_share_service_client
        else:
            rest = AzureFilesRESTClient(AzureFilesEntraIdConfig(accountUrl=value, tenantId="t", clientId="c", clientSecret="s"))
            build = rest.get_async_share_service_client
        with pytest.raises((AzureBlobConfigurationError, AzureFilesConfigurationError)):
            await build()
        leaked = [session for session in made if not session.closed]
        for session in leaked:
            await session.close()
        assert made, "the build never reached the transport, so this case tests nothing"
        assert leaked == [], f"{len(leaked)} guarded session(s) left open of {len(made)}"


class TestNextcloudBehindAProxy:
    """With HTTPS_PROXY set and the host listed in PIPESHUB_PROXY_ALLOWED_HOSTS, a personal
    Nextcloud client still never hands a name it cannot resolve to the proxy: the proxy would
    look it up, unchecked, and could reach a private address."""

    @pytest.fixture(autouse=True)
    def _listed_behind_a_proxy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agents.mcp import url_guard

        monkeypatch.setenv(url_guard.PROXY_ALLOWED_HOSTS_ENV, "*.corp.example")
        # HTTPS_PROXY, as urllib reads it (the module's autouse fixture clears the environment's).
        monkeypatch.setattr("urllib.request.getproxies", lambda: {"https": "http://proxy.corp.example:3128"})
        monkeypatch.setattr("urllib.request.proxy_bypass", lambda _host: False)

        def nxdomain(*_a: object, **_k: object) -> list:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", nxdomain)

    @staticmethod
    def _recording(guard: object) -> list:
        sent: list = []

        def answer(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, request=request)

        guard._inner = httpx.MockTransport(answer)  # type: ignore[attr-defined]
        return sent

    async def test_the_username_password_client_does_not_send_the_name(self) -> None:
        client = NextcloudRESTClientViaUsernamePassword("https://cloud.corp.example", "me", "pw", public_only=True)
        http = await client._ensure_client()
        assert isinstance(http._transport, NextcloudGuardedTransport)
        assert http._transport._proxied, "the test must run behind the proxy"
        sent = self._recording(http._transport)
        with pytest.raises(NextcloudAddressNotAllowedError):
            await http.get("https://cloud.corp.example/ocs/v1.php/cloud/user")
        assert sent == []

    async def test_the_bearer_client_does_not_send_the_name(self) -> None:
        client = NextcloudRESTClientViaToken("https://cloud.corp.example", "tok", public_only=True)
        http = await client._ensure_client()
        guard = http._transport._guard_for(httpx.Request("GET", "https://cloud.corp.example/ocs"))
        assert guard._proxied, "the test must run behind the proxy"
        sent = self._recording(guard)
        with pytest.raises(httpx.ConnectError):
            await http.get("https://cloud.corp.example/ocs/v1.php/cloud/user")
        assert sent == []
