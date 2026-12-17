"""Storage connectors keep every request on addresses their scope may reach, redirects included.

The endpoint (or a key file's token_uri, or a GitLab instance URL) is typed by whoever creates
the connector, and any member can create a personal one. Pinned here:

- MinIO: aiobotocore follows a 307 to an IP literal, which aiohttp dials without asking the
  resolver. The data source and the client refuse that hop, personal or team, whatever
  PIPESHUB_BLOCK_PRIVATE_ADDRESSES says. The data source takes the client's scope.
- Azure Blob/Files: a team client sends through the guarded transport too.
- MinIO and Azure endpoints are checked at save time with the scope the router passes.
- GCS: token_uri follows the scope's rule, and the token refresh is pinned.
- GitLab: an org OAuth app vouches only for its own origin.

The attacker's redirector is a public host: ``*.redirector.test`` answers 127.0.0.1 locally and
the guard's verdict treats that one name as public. Everything else runs the real code, and the
marker on 127.0.0.1 counts every request that reaches it.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiobotocore.config import AioConfig

import app.connectors.sources.web.address_guard as web_guard
import app.sources.client.azure.azure_blob as azure_blob
import app.sources.client.minio.minio as minio_client
from app.utils.url_fetcher import PRIVATE_ADDRESS_SWITCH_ENV

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

_MARKER_BODY = b"MARKER_LOOPBACK_BODY"
_REAL_GAI = socket.getaddrinfo
_REAL_CHECK = web_guard._check


class _Servers:
    def __init__(self) -> None:
        self.hits: list[tuple[str, str]] = []
        hits = self.hits

        class Marker(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                hits.append(("marker", self.path))
                self.send_response(200)
                self.send_header("Content-Length", str(len(_MARKER_BODY)))
                self.end_headers()
                self.wfile.write(_MARKER_BODY)

            do_POST = do_GET

            def log_message(self, *_a: object) -> None:
                pass

        self._marker = ThreadingHTTPServer(("127.0.0.1", 0), Marker)
        self.marker_port = self._marker.server_address[1]
        marker_port = self.marker_port

        class Redirector(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                hits.append(("redirector", self.path))
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{marker_port}/latest/meta-data/iam")
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_HEAD = do_POST = do_GET

            def log_message(self, *_a: object) -> None:
                pass

        self._redirector = ThreadingHTTPServer(("127.0.0.1", 0), Redirector)
        self.redirector_port = self._redirector.server_address[1]
        for server in (self._marker, self._redirector):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    @property
    def marker_hits(self) -> list[tuple[str, str]]:
        return [h for h in self.hits if h[0] == "marker"]

    def close(self) -> None:
        for server in (self._marker, self._redirector):
            server.shutdown()
            server.server_close()


def _is_redirector(value: object) -> bool:
    return isinstance(value, str) and "redirector.test" in value


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Servers]:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    # The modelled public host: its name answers 127.0.0.1, and only its own verdict is "public".
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, *a, **k: _REAL_GAI("127.0.0.1" if _is_redirector(host) else host, *a, **k),
    )
    monkeypatch.setattr(
        web_guard, "_check",
        lambda host, address, **kw: None if _is_redirector(host) else _REAL_CHECK(host, address, **kw),
    )
    for module in (minio_client, azure_blob, web_guard):
        real = module.check_url_allowed
        monkeypatch.setattr(
            module, "check_url_allowed",
            lambda url, real=real, **kw: None if _is_redirector(url) else real(url, **kw),
        )
    s = _Servers()
    yield s
    s.close()


_SCOPES = [
    pytest.param(True, "true", id="personal-block-on"),
    pytest.param(True, "", id="personal-default"),
    pytest.param(False, "true", id="team-block-on"),
    pytest.param(False, "", id="team-default"),
]


def _minio_rest(endpoint: str, *, public_only: bool) -> minio_client.MinIORESTClientViaAccessKey:
    rest = minio_client.MinIORESTClientViaAccessKey(
        access_key_id="AKIADUMMY", secret_access_key="dummysecret", endpoint_url=endpoint,
        bucket_name="bkt", use_ssl=False, verify_ssl=False, public_only=public_only,
    )
    # One attempt: a refused hop is retried with backoff, and the first is all this needs.
    rest.get_session().set_default_client_config(AioConfig(retries={"mode": "standard", "total_max_attempts": 1}))
    return rest


class TestMinIORedirectToLiteral:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("public_only", "block"), _SCOPES)
    async def test_data_source_get_object_never_reaches_loopback(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch, public_only: bool, block: str,
    ) -> None:
        from app.sources.external.minio.minio import MinIODataSource

        monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, block)
        rest = _minio_rest(f"http://redirector.test:{servers.redirector_port}", public_only=public_only)
        response = await MinIODataSource(minio_client.MinIOClient(rest)).get_object(Bucket="bkt", Key="obj")
        body = await response.data["Body"].read() if response.success and response.data else None
        assert body != _MARKER_BODY
        assert not response.success
        assert any(h[0] == "redirector" for h in servers.hits), "the request never left, so this tests nothing"
        assert servers.marker_hits == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("public_only", "block"), _SCOPES)
    async def test_client_get_object_never_reaches_loopback(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch, public_only: bool, block: str,
    ) -> None:
        monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, block)
        rest = _minio_rest(f"http://redirector.test:{servers.redirector_port}", public_only=public_only)
        body = None
        with pytest.raises(Exception):  # noqa: B017 - botocore's connection error, whichever it is
            async with await rest.get_s3_client() as s3:
                body = await (await s3.get_object(Bucket="bkt", Key="obj"))["Body"].read()
        assert body != _MARKER_BODY
        assert servers.marker_hits == []

    @pytest.mark.asyncio
    async def test_data_source_takes_the_client_scope(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.sources.external.minio.minio import MinIODataSource

        monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
        for public_only in (True, False):
            rest = _minio_rest("http://minio.example:9000", public_only=public_only)
            config = MinIODataSource(minio_client.MinIOClient(rest))._get_client_kwargs()["config"]
            assert config.http_session_cls.keywords["allow_private"] is (not public_only)


class TestAzureTeamClientIsGuarded:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("public_only", [True, False], ids=["personal", "team"])
    async def test_redirect_to_loopback_is_refused(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch, public_only: bool,
    ) -> None:
        monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
        cs = (
            "DefaultEndpointsProtocol=http;AccountName=acct;AccountKey=ZHVtbXlrZXk=;"
            f"BlobEndpoint=http://redirector.test:{servers.redirector_port}/acct"
        )
        rest = azure_blob.AzureBlobRESTClient(
            azure_blob.AzureBlobConnectionStringConfig(azureBlobConnectionString=cs), public_only=public_only,
        )
        client = await rest.get_async_blob_service_client()
        try:
            # Refused hops are retried with backoff; the first try is all this needs.
            with pytest.raises(Exception):  # noqa: B017 - the SDK's error, or the time limit
                await asyncio.wait_for(client.get_service_properties(), timeout=5)
        finally:
            await client.close()
        assert any(h[0] == "redirector" for h in servers.hits), "the request never left, so this tests nothing"
        assert servers.marker_hits == []


class TestEndpointCheckedAtSave:
    @pytest.mark.parametrize(
        ("connector", "auth"),
        [
            ("blob", {"azureBlobConnectionString": "DefaultEndpointsProtocol=http;AccountName=a;AccountKey=ZHVtbXlrZXk=;BlobEndpoint=http://{host}:10000/a"}),
            ("blob", {"authType": "ENTRA_ID", "accountUrl": "https://{host}/"}),
            ("files", {"authType": "CONNECTION_STRING", "connectionString": "DefaultEndpointsProtocol=http;AccountName=a;AccountKey=ZHVtbXlrZXk=;FileEndpoint=http://{host}:10000/a"}),
            ("minio", {"endpointUrl": "http://{host}:9000", "useSsl": False}),
        ],
    )
    def test_scope_decides(self, monkeypatch: pytest.MonkeyPatch, connector: str, auth: dict[str, object]) -> None:
        if connector == "blob":
            from app.connectors.sources.azure_blob.connector import (
                AzureBlobConnector as cls,
            )
        elif connector == "files":
            from app.connectors.sources.azure_files.connector import (
                AzureFilesConnector as cls,
            )
        else:
            from app.connectors.sources.minio.connector import MinIOConnector as cls

        def problems(host: str, *, public_only: bool) -> list[str]:
            return cls.auth_config_problems(
                {k: v.format(host=host) if isinstance(v, str) else v for k, v in auth.items()}, public_only=public_only,
            )

        monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
        for host in ("10.0.0.5", "100.64.0.1", "192.168.0.6", "127.0.0.1", "169.254.169.254"):
            assert problems(host, public_only=True), f"personal saved {host}"
        assert problems("10.0.0.5", public_only=False) == []
        for host in ("127.0.0.1", "169.254.169.254"):
            assert problems(host, public_only=False), f"team saved {host}"
        assert problems("storage.example.com", public_only=True) == []
        monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, "true")
        assert problems("10.0.0.5", public_only=False)


class TestRouterPassesTheServerScope:
    @pytest.mark.parametrize(
        ("scope", "public_only"),
        [("personal", True), ("team", False), (None, True), ("TEAM ", True)],
    )
    def test_save_hooks_get_the_scope_rule(self, scope: object, public_only: bool) -> None:
        from app.connectors.api import router

        seen: dict[str, bool] = {}

        class Spy:
            @classmethod
            def auth_config_problems(cls, _auth: dict, *, public_only: bool = True) -> list[str]:
                seen["config"] = public_only
                return []

            @classmethod
            def auth_save_problem(cls, _auth: dict, _stored: object, *, public_only: bool = True) -> None:
                seen["save"] = public_only

        with patch.object(router.ConnectorFactory, "get_connector_class", return_value=Spy):
            # A client-sent connectorScope in the settings must not decide.
            router._require_valid_auth_config("MinIO", {"connectorScope": "team"}, scope=scope)
            router._reject_auth_the_connector_refuses("MinIO", {"connectorScope": "team"}, None, scope=scope)
        assert seen == {"config": public_only, "save": public_only}


def _service_account(token_uri: str) -> dict[str, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ).decode()
    return {
        "type": "service_account", "project_id": "p", "private_key_id": "k", "private_key": pem,
        "client_email": "a@p.iam.gserviceaccount.com", "token_uri": token_uri,
    }


class TestGCSTokenUri:
    def test_personal_token_uri_must_be_public(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.sources.client.gcs.gcs import GCSRESTClientViaServiceAccount
        from app.sources.client.http.address_guard import AddressNotAllowedError

        monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
        for uri in ("http://10.0.0.5/token", "http://100.64.0.1/token", "http://[fd00::1]/token"):
            with pytest.raises(AddressNotAllowedError):
                GCSRESTClientViaServiceAccount(_service_account(uri), public_only=True)._get_credentials()
        # A team connector keeps the deployment rule.
        GCSRESTClientViaServiceAccount(_service_account("http://10.0.0.5/token"), public_only=False)._get_credentials()

    @pytest.mark.parametrize("public_only", [True, False], ids=["personal", "team"])
    def test_token_refresh_is_pinned(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch, public_only: bool,
    ) -> None:
        """A token_uri that passed its first check (DNS answering public then) can't be refreshed
        against loopback: the refresh session checks the address it connects to."""
        import app.sources.client.gcs.gcs as gcs

        monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
        monkeypatch.setattr(gcs, "check_url_allowed", lambda *_a, **_k: None)  # the rebinding window
        client = gcs.GCSRESTClientViaServiceAccount(
            _service_account(f"http://127.0.0.1:{servers.marker_port}/token"), public_only=public_only,
        )
        session = client.get_client()._http
        with pytest.raises(Exception):  # noqa: B017 - refused, or google-auth's RefreshError before the fix
            session.credentials.refresh(session._auth_request)
        assert servers.marker_hits == []


class TestGitLabOrgAppOrigin:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("typed", "public_only"),
        [
            ("", False),
            ("https://gitlab.example.com", False),
            ("https://GitLab.example.com:443/", False),
            ("https://gitlab.example.com:8443", True),
            ("http://gitlab.example.com", True),
            ("https://10.0.0.5", True),
            ("https://10.0.0.5\\@gitlab.example.com", True),
            ("https://user@gitlab.example.com", True),
        ],
    )
    async def test_vouch_only_for_the_app_origin(
        self, monkeypatch: pytest.MonkeyPatch, typed: str, public_only: bool,
    ) -> None:
        from app.utils import oauth_config

        async def org_app(**_k: object) -> dict:
            return {"_id": "app1", "orgId": "o1", "config": {"instanceUrl": "https://gitlab.example.com"}}

        monkeypatch.setattr(oauth_config, "fetch_oauth_config_by_id", org_app)
        auth = {"connectorScope": "personal", "connectorType": "GitLab Personal", "oauthConfigId": "app1", "instanceUrl": typed}
        assert await oauth_config.oauth_app_public_only(auth, MagicMock(), logging.getLogger("t")) is public_only


# ---------------------------------------------------------------------------
# Review follow-ups (GHSA-w45m)
# ---------------------------------------------------------------------------

_INTERNAL = "internal.test"  # a host an admin listed in WEB_CONNECTOR_ALLOWED_HOSTS


@pytest.fixture
def operator_host(servers: _Servers, monkeypatch: pytest.MonkeyPatch) -> str:
    """``internal.test`` listed in WEB_CONNECTOR_ALLOWED_HOSTS and answering the marker (loopback),
    which the operator list opens to a team crawl. Returns the marker URL under that name."""
    gai = socket.getaddrinfo
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, *a, **k: gai("127.0.0.1" if host == _INTERNAL else host, *a, **k),
    )
    monkeypatch.setenv(web_guard.ALLOWED_HOSTS_ENV, _INTERNAL)
    web_guard._allowed_hosts.cache_clear()
    yield f"http://{_INTERNAL}:{servers.marker_port}/latest/meta-data/iam"
    web_guard._allowed_hosts.cache_clear()


async def _through_proxy(proxy_port: int, url: str) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    try:
        writer.write(f"GET {url} HTTP/1.1\r\nHost: {_INTERNAL}\r\n\r\n".encode())
        await writer.drain()
        return await asyncio.wait_for(reader.read(), timeout=5)
    finally:
        writer.close()


def _connector(cls: type, scope: str) -> object:
    processor = MagicMock()
    processor.org_id = "org-1"
    return cls(logging.getLogger("t"), processor, MagicMock(), MagicMock(), "conn-1", scope, "user-1")


class TestWebAndRSSFollowTheScope:
    """WEB_CONNECTOR_ALLOWED_HOSTS opens internal hosts to an admin's (team) crawl, never to a
    member's personal Web or RSS connector: not through the session, the fetch fallbacks, the
    pre-checks or the headless browser's guard proxy."""

    @pytest.mark.parametrize(("scope", "operator_hosts"), [("personal", False), ("team", True), ("", False)])
    def test_connector_takes_its_scope(self, scope: str, operator_hosts: bool) -> None:
        from app.connectors.sources.rss.connector import RSSConnector
        from app.connectors.sources.web.connector import WebConnector

        for cls in (WebConnector, RSSConnector):
            assert _connector(cls, scope)._operator_hosts is operator_hosts

    def test_every_fetch_in_the_connectors_passes_the_rule(self) -> None:
        import ast
        import inspect

        from app.connectors.sources.rss import connector as rss
        from app.connectors.sources.web import connector as web

        checked = 0
        for module in (web, rss):
            for node in ast.walk(ast.parse(inspect.getsource(module))):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                if name in {"fetch_url_with_fallback", "is_unsafe_url", "create_guarded_session"} or (
                    name == "fetch" and any(k.arg == "context_key" for k in node.keywords)
                ):
                    checked += 1
                    passed = {k.arg: ast.unparse(k.value) for k in node.keywords}
                    assert passed.get("operator_hosts") == "self._operator_hosts", (
                        f"{module.__name__}:{node.lineno} {name}() does not pass the connector's rule"
                    )
        assert checked >= 15, "the scan found too few calls to mean anything"

    async def test_precheck(self, operator_host: str) -> None:
        assert await web_guard.is_unsafe_url(operator_host) is False
        assert await web_guard.is_unsafe_url(operator_host, operator_hosts=False) is True

    @pytest.mark.parametrize("browser_like", [False, True], ids=["aiohttp", "curl-cloudscraper-aiohttp"])
    async def test_fetch_fallback(self, servers: _Servers, operator_host: str, browser_like: bool) -> None:
        from app.connectors.sources.web.fetch_strategy import fetch_url_with_fallback

        async with web_guard.create_guarded_session(operator_hosts=False) as session:
            result = await fetch_url_with_fallback(
                operator_host, session, logging.getLogger("t"), operator_hosts=False, browser_like=browser_like,
                max_retries_per_strategy=1, timeout=5,
            )
        assert result is None or result.content_bytes != _MARKER_BODY
        assert servers.marker_hits == []
        async with web_guard.create_guarded_session() as session:
            result = await fetch_url_with_fallback(
                operator_host, session, logging.getLogger("t"), browser_like=False, timeout=5,
            )
        assert result is not None and result.content_bytes == _MARKER_BODY, "a team crawl keeps the operator's hosts"

    async def test_browser_guard_proxy(self, servers: _Servers, operator_host: str) -> None:
        from app.connectors.sources.web.crawl4ai_fetcher import Crawl4AIFetcher

        fetcher = Crawl4AIFetcher()
        await fetcher._start_proxy()
        fetcher._loop = asyncio.get_running_loop()
        try:
            personal = fetcher._config_for(browser_like=True, context_key="c1", operator_hosts=False).proxy_config
            team = fetcher._config_for(browser_like=True, context_key="c1").proxy_config
            assert personal.server != team.server
            port = lambda server: int(server.rsplit(":", 1)[1])  # noqa: E731
            assert b"403 Forbidden" in await _through_proxy(port(personal.server), operator_host)
            assert servers.marker_hits == []
            assert _MARKER_BODY in await _through_proxy(port(team.server), operator_host)
        finally:
            fetcher._loop = None
            await fetcher._close_proxy()

    async def test_failed_proxy_start_is_unwound_so_a_retry_starts_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The second (personal) guard proxy failing to bind must not leave a running loop
        behind: start() would then skip the proxies on every retry."""
        import app.connectors.sources.web.crawl4ai_fetcher as fetcher_mod

        real_start = fetcher_mod.start_guard_proxy
        calls: list[bool] = []

        async def flaky(*args: object, operator_hosts: bool = True, **kwargs: object) -> asyncio.Server:
            calls.append(operator_hosts)
            if len(calls) == 2:
                raise OSError("address in use")
            return await real_start(*args, operator_hosts=operator_hosts, **kwargs)

        monkeypatch.setattr(fetcher_mod, "start_guard_proxy", flaky)
        monkeypatch.setattr(fetcher_mod.Crawl4AIFetcher, "_supervisor_for", AsyncMock())
        fetcher = fetcher_mod.Crawl4AIFetcher()
        with pytest.raises(OSError):
            await fetcher.start()
        assert fetcher._loop is None and fetcher._thread is None and fetcher._proxy is None
        try:
            await fetcher.start()
            assert fetcher._proxy is not None and fetcher._public_proxy is not None
            assert fetcher._semaphore is not None
        finally:
            await fetcher.close()
        assert calls == [True, False, True, False]


class TestChatFetchIgnoresTheOperatorHosts:
    """WEB_CONNECTOR_ALLOWED_HOSTS is the admin's list for team crawls. A chat's or agent's fetch
    never uses it: not the URL check, the session, a fallback, a redirect or the browser's proxy."""

    async def test_an_operator_host_is_refused(
        self, servers: _Servers, operator_host: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import app.web.fetch.http as chat_http
        from app.connectors.sources.web.fetch_strategy import fetch_url_with_fallback
        from app.web.deadline import Deadline
        from app.web.errors import WebError

        with pytest.raises(WebError):
            await chat_http.fetch_public(operator_host, Deadline.after(10))
        # The session and every fallback hold on their own too, without the chat's own URL check.
        monkeypatch.setattr(chat_http, "check_public", AsyncMock())
        body = None
        with contextlib.suppress(WebError):
            body = (await chat_http.fetch_public(operator_host, Deadline.after(10))).content
        assert body != _MARKER_BODY
        assert servers.marker_hits == []
        async with web_guard.create_guarded_session() as session:
            result = await fetch_url_with_fallback(operator_host, session, logging.getLogger("t"), browser_like=False, timeout=5)
        assert result is not None and result.content_bytes == _MARKER_BODY, "a team crawl keeps the operator's hosts"

    async def test_the_browser_loads_the_page_through_the_public_guard_proxy(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from types import SimpleNamespace

        import app.connectors.sources.web.crawl4ai_fetcher as crawl4ai
        import app.web.fetch.browser as chat_browser
        from app.web.deadline import Deadline

        fetcher = MagicMock()
        fetcher.fetch = AsyncMock(return_value=SimpleNamespace(
            url="https://a.example/", status_code=200, success=True, html="<p>page</p>", error=None,
        ))

        @contextlib.asynccontextmanager
        async def shared(**_kw: object) -> AsyncIterator[MagicMock]:
            yield fetcher

        monkeypatch.setattr(crawl4ai, "shared_fetcher", shared)
        monkeypatch.setattr(chat_browser, "check_public", AsyncMock())
        await chat_browser.BrowserRenderer().render("https://a.example/", Deadline.after(10))
        # The proxy that refuses the operator's hosts: TestWebAndRSSFollowTheScope.test_browser_guard_proxy.
        assert fetcher.fetch.call_args.kwargs.get("operator_hosts") is False

    def test_every_chat_fetch_passes_operator_hosts_false(self) -> None:
        import ast
        import inspect

        import app.web.fetch.browser as chat_browser
        import app.web.fetch.http as chat_http

        checked = 0
        for module in (chat_http, chat_browser):
            for node in ast.walk(ast.parse(inspect.getsource(module))):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                if name in {"fetch_url_with_fallback", "create_guarded_session", "is_unsafe_url"} or (
                    name == "fetch" and any(k.arg == "context_key" for k in node.keywords)
                ):
                    checked += 1
                    passed = {k.arg: ast.unparse(k.value) for k in node.keywords}
                    assert passed.get("operator_hosts") == "False", f"{module.__name__}:{node.lineno} {name}()"
        assert checked >= 3, "the scan found too few calls to mean anything"


def _answer(monkeypatch: pytest.MonkeyPatch, name: str, address: str) -> None:
    """``name`` resolves to ``address`` here, over whatever the test already patched."""
    gai = socket.getaddrinfo
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, a[0] if a else 0))]
        if host == name else gai(host, *a, **k),
    )


class _Proxy:
    """A forward proxy that answers for any host: with a ``target``, the redirector (``redirector.test``,
    or a token request) redirects to it; anything else is counted as reached and answered with the marker body."""

    def __init__(self, target: str | None = None) -> None:
        self.reached: list[str] = []
        self.redirected: list[str] = []
        reached, redirected = self.reached, self.redirected

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                # The redirector by name (aiohttp), or by its checked address (the pinned GCS token request).
                if target and ("redirector.test" in self.path or self.path.endswith("/token")):
                    redirected.append(self.path)
                    self.send_response(307)
                    self.send_header("Location", target)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                reached.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", str(len(_MARKER_BODY)))
                self.end_headers()
                self.wfile.write(_MARKER_BODY)

            do_POST = do_HEAD = do_GET

            def log_message(self, *_a: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class TestAzureTeamBehindProxy:
    """A team Azure client keeps HTTP(S)_PROXY, as azure-core's own transport does; each proxied
    hop's host is still checked here, since the proxy, not the session's resolver, looks it up.
    A personal client never sends a host to the proxy."""

    @staticmethod
    async def _get(public_only: bool, url: str) -> None:
        from app.sources.client.azure.guarded_transport import guarded_transport

        transport = guarded_transport(public_only=public_only)
        try:
            async with transport.session.get(url) as response:
                await response.read()
        finally:
            await transport.close()

    async def test_a_team_client_goes_through_the_proxy(self, servers: _Servers, monkeypatch: pytest.MonkeyPatch) -> None:
        proxy = _Proxy()
        try:
            monkeypatch.setenv("HTTP_PROXY", proxy.url)
            monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
            await self._get(False, "http://s3.redirector.test:9000/container")
            assert proxy.reached, "a team connector keeps the deployment's proxy"
        finally:
            proxy.close()

    async def test_a_team_redirect_to_a_metadata_name_never_reaches_the_proxy(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        proxy = _Proxy("http://metadata.test/computeMetadata/v1/")
        try:
            monkeypatch.setenv("HTTP_PROXY", proxy.url)
            monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
            gai = socket.getaddrinfo
            monkeypatch.setattr(
                socket, "getaddrinfo",
                lambda host, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", a[0] if a else 0))]
                if host == "metadata.test" else gai(host, *a, **k),
            )
            with pytest.raises(web_guard.UnsafeAddressError):
                await self._get(False, f"http://redirector.test:{servers.redirector_port}/container")
            assert proxy.redirected, "the request never reached the proxy, so this tests nothing"
            assert proxy.reached == [], "the redirect's host went to the proxy unchecked"
        finally:
            proxy.close()

    async def test_a_personal_client_never_uses_the_proxy(self, servers: _Servers, monkeypatch: pytest.MonkeyPatch) -> None:
        proxy = _Proxy()
        try:
            monkeypatch.setenv("HTTP_PROXY", proxy.url)
            with pytest.raises(aiohttp.ClientError):  # a direct dial, nothing listens on 9000
                await self._get(True, "http://s3.redirector.test:9000/container")
            assert proxy.reached == [] and proxy.redirected == []
        finally:
            proxy.close()


    async def test_a_proxy_named_on_a_blocked_address_is_accepted(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The proxy is operator configuration: the resolver accepts its host, here a name on loopback
        (never allowed as a target) with private addresses blocked."""
        proxy = _Proxy()
        try:
            monkeypatch.setenv("HTTP_PROXY", proxy.url.replace("127.0.0.1", "proxy.test"))
            monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, "true")
            _answer(monkeypatch, "proxy.test", "127.0.0.1")
            await self._get(False, "http://s3.redirector.test:9000/container")
            assert proxy.reached, "the team client never got through its proxy"
        finally:
            proxy.close()

    async def test_a_direct_hop_to_the_proxy_host_is_checked(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """NO_PROXY sends a request for the proxy's own host directly; the resolver trusts that host,
        so the hop check must still refuse it when it answers a blocked address."""
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.test:3128")
        monkeypatch.setenv("NO_PROXY", "proxy.test")
        monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, "true")
        _answer(monkeypatch, "proxy.test", "127.0.0.1")
        with pytest.raises(web_guard.UnsafeAddressError):
            await self._get(False, f"http://proxy.test:{servers.marker_port}/latest/meta-data/iam")
        assert servers.marker_hits == []


class TestMinIOTeamBehindProxy:
    """A team MinIO connector keeps HTTP(S)_PROXY; a redirect's host name is still checked here,
    though the proxy, not the session's resolver, looks it up."""

    @pytest.mark.parametrize(
        ("name", "answer", "block"),
        [("minio-internal.test", "10.0.0.5", "true"), ("metadata.test", "169.254.169.254", "")],
        ids=["private-name-block-on", "metadata-name"],
    )
    async def test_redirect_to_a_private_name_never_reaches_the_proxy(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch, name: str, answer: str, block: str,
    ) -> None:
        from app.sources.external.minio.minio import MinIODataSource

        proxy = _Proxy(f"http://{name}/bkt/obj")
        try:
            monkeypatch.setenv("HTTP_PROXY", proxy.url)
            monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, block)
            gai = socket.getaddrinfo
            monkeypatch.setattr(
                socket, "getaddrinfo",
                lambda host, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answer, a[0] if a else 0))]
                if host == name else gai(host, *a, **k),
            )
            rest = _minio_rest(f"http://redirector.test:{servers.redirector_port}", public_only=False)
            response = await MinIODataSource(minio_client.MinIOClient(rest)).get_object(Bucket="bkt", Key="obj")
            assert not response.success
            assert proxy.redirected, "the request never left, so this tests nothing"
            assert proxy.reached == [], "the redirect's host went to the proxy unchecked"
        finally:
            proxy.close()

    async def test_the_endpoint_still_goes_through_the_proxy(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        proxy = _Proxy()
        try:
            monkeypatch.setenv("HTTP_PROXY", proxy.url)
            monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
            rest = _minio_rest("http://s3.redirector.test:9000", public_only=False)
            async with await rest.get_s3_client() as s3:
                with pytest.raises(Exception):  # noqa: B017 - the marker body is no S3 answer
                    await s3.list_buckets()
            assert proxy.reached, "a team connector keeps the deployment's proxy"
        finally:
            proxy.close()

    async def test_a_proxy_named_on_a_blocked_address_is_accepted(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        proxy = _Proxy()
        try:
            monkeypatch.setenv("HTTP_PROXY", proxy.url.replace("127.0.0.1", "proxy.test"))
            monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, "true")
            _answer(monkeypatch, "proxy.test", "127.0.0.1")
            rest = _minio_rest("http://s3.redirector.test:9000", public_only=False)
            async with await rest.get_s3_client() as s3:
                with pytest.raises(Exception):  # noqa: B017 - the marker body is no S3 answer
                    await s3.list_buckets()
            assert proxy.reached, "the team client never got through its proxy"
        finally:
            proxy.close()

    async def test_real_path_with_the_connector_retry_budget(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The connector's retry budget is the session's default config; the guard must survive
        the merge with it, on every retry."""
        from app.sources.external.minio.minio import MinIODataSource

        monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
        rest = minio_client.MinIORESTClientViaAccessKey(
            access_key_id="AKIADUMMY", secret_access_key="dummysecret",
            endpoint_url=f"http://redirector.test:{servers.redirector_port}",
            bucket_name="bkt", use_ssl=False, verify_ssl=False, public_only=False,
        )
        rest.get_session().set_default_client_config(AioConfig(retries={"mode": "standard", "total_max_attempts": 3}))
        source = MinIODataSource(minio_client.MinIOClient(rest))
        async with source._client() as s3:
            assert s3.meta.config.retries["total_max_attempts"] == 3
            assert s3.meta.config.http_session_cls.func is minio_client._GuardedAIOHTTPSession
        response = await source.get_object(Bucket="bkt", Key="obj")
        assert not response.success
        assert len([h for h in servers.hits if h[0] == "redirector"]) >= 2, "retries ran"
        assert servers.marker_hits == []


class TestGCSTokenRedirect:
    """A public token_uri that redirects inward: the refresh session checks every hop, behind an
    environment proxy too, so the token request never reaches the redirect's target."""

    def test_the_guarded_session_asks_for_the_storage_scopes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """storage.Client scopes only its own copy of the credentials, so the session the client
        is handed must carry the scopes itself, or the token it gets is good for no storage call."""
        from google.auth import jwt
        from google.oauth2 import _client

        import app.sources.client.gcs.gcs as gcs

        monkeypatch.setattr(gcs, "check_url_allowed", lambda *_a, **_k: None)
        sent: dict = {}

        def token_endpoint(_request: object, _token_uri: str, body: dict, **_kw: object) -> dict:
            sent.update(body)
            return {"access_token": "t", "expires_in": 3600}

        monkeypatch.setattr(_client, "_token_endpoint_request", token_endpoint)
        session = gcs.GCSRESTClientViaServiceAccount(
            _service_account("https://oauth2.googleapis.com/token"),
        ).get_client()._http
        session.credentials.refresh(session._auth_request)
        claims = jwt.decode(sent["assertion"], verify=False)
        assert set(gcs.storage.Client.SCOPE) <= set(claims.get("scope", "").split())

    @pytest.mark.parametrize("proxied", [False, True], ids=["direct", "env-proxy"])
    @pytest.mark.parametrize(("public_only", "block"), _SCOPES)
    def test_refresh_never_follows_inward(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch, public_only: bool, block: str, proxied: bool,
    ) -> None:
        import app.sources.client.gcs.gcs as gcs
        import app.sources.client.http.address_guard as http_guard
        from app.utils.url_fetcher import PublicTarget

        monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, block)
        real = http_guard.resolve_public_http_target
        monkeypatch.setattr(
            http_guard, "resolve_public_http_target",
            lambda url, **kw: PublicTarget("http", "redirector.test", servers.redirector_port, (ipaddress.ip_address("127.0.0.1"),))
            if _is_redirector(url) else real(url, **kw),
        )
        monkeypatch.setattr(gcs, "check_url_allowed", lambda *_a, **_k: None)
        proxy = _Proxy("http://169.254.169.254/computeMetadata/v1/") if proxied else None
        try:
            if proxy:
                monkeypatch.setenv("HTTP_PROXY", proxy.url)
            client = gcs.GCSRESTClientViaServiceAccount(
                _service_account(f"http://redirector.test:{servers.redirector_port}/token"), public_only=public_only,
            )
            session = client.get_client()._http
            with pytest.raises(Exception) as refused:  # the guard's refusal, wrapped by google-auth
                session.credentials.refresh(session._auth_request)
            assert "MARKER" not in str(refused.value)
            assert servers.marker_hits == []
            if proxy:
                assert proxy.redirected, "the token request never reached the proxy, so this tests nothing"
                assert proxy.reached == []
            else:
                assert any(h[0] == "redirector" for h in servers.hits), "the request never left, so this tests nothing"
        finally:
            if proxy:
                proxy.close()


class TestAzureSecondaryEndpoint:
    def test_checked_at_save(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from azure.storage.blob import BlobServiceClient
        from azure.storage.fileshare import ShareServiceClient

        from app.sources.client.azure.connection_string import endpoint_problem

        monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
        base = "DefaultEndpointsProtocol=https;AccountName=a;AccountKey=ZHVtbXlrZXk=;"
        for cls, service in ((BlobServiceClient, "Blob"), (ShareServiceClient, "File")):
            primary = f"{service}Endpoint=https://a.{service.lower()}.example.com/;"
            for secondary in ("http://10.0.0.5:10000/a", "10.0.0.5:10000", "https://169.254.169.254/"):
                cs = f"{base}{primary}{service}SecondaryEndpoint={secondary}"
                assert endpoint_problem(cs, cls, public_only=True), f"personal saved secondary {secondary}"
            cs = f"{base}{primary}{service}SecondaryEndpoint=http://10.0.0.5:10000/a"
            assert endpoint_problem(cs, cls, public_only=False) is None
            cs = f"{base}{primary}{service}SecondaryEndpoint=http://127.0.0.1:10000/a"
            assert endpoint_problem(cs, cls, public_only=False), "team saved a loopback secondary"
            assert endpoint_problem(f"{base}EndpointSuffix=core.windows.net", cls, public_only=True) is None

    @pytest.mark.parametrize("public_only", [True, False], ids=["personal", "team"])
    async def test_secondary_requests_go_through_the_guard(
        self, servers: _Servers, monkeypatch: pytest.MonkeyPatch, public_only: bool,
    ) -> None:
        monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
        cs = (
            "DefaultEndpointsProtocol=http;AccountName=acct;AccountKey=ZHVtbXlrZXk=;"
            f"BlobEndpoint=http://redirector.test:{servers.redirector_port}/acct;"
            f"BlobSecondaryEndpoint=127.0.0.1:{servers.marker_port}"
        )
        rest = azure_blob.AzureBlobRESTClient(
            azure_blob.AzureBlobConnectionStringConfig(azureBlobConnectionString=cs), public_only=public_only,
        )
        client = await rest.get_async_blob_service_client()
        try:
            # get_service_stats is sent to the secondary only.
            with pytest.raises(Exception):  # noqa: B017 - the SDK's error, or the time limit
                await asyncio.wait_for(client.get_service_stats(), timeout=5)
        finally:
            await client.close()
        assert servers.marker_hits == []


class TestGitLabTokenExchangeAndRefresh:
    """A personal connector linked to an org app: its token exchange and refresh go to the app's
    server, never to an instance URL the person typed (another port, an address, ``\\@`` tricks)."""

    _APP = {
        "_id": "app1", "orgId": "o1",
        "config": {"instanceUrl": "https://gitlab.example.com", "clientId": "cid", "clientSecret": "sec"},
    }
    _TYPED = ["https://gitlab.example.com:8443", "https://10.0.0.5", "https://10.0.0.5\\@gitlab.example.com"]

    @pytest.mark.parametrize("typed", _TYPED)
    async def test_exchange_goes_to_the_app(self, typed: str) -> None:
        from app.connectors.api import router
        from app.utils.oauth_config import get_oauth_config

        auth = {"oauthConfigId": "app1", "connectorScope": "personal", "instanceUrl": typed,
                "tokenUrl": f"{typed}/oauth/token", "authorizeUrl": f"{typed}/oauth/authorize"}
        with patch.object(router, "resolve_shared_oauth_config_for_flow", AsyncMock(return_value=self._APP)):
            flow = await router._build_oauth_flow_config(
                auth, "GITLAB", "o1", MagicMock(), logging.getLogger("t"), registry_type="GitLab",
                user_id="u1", connector={"scope": "personal", "createdBy": "u1"},
            )
        config = get_oauth_config(flow)
        assert config.token_url.startswith("https://gitlab.example.com/"), config.token_url
        assert config.authorize_url.startswith("https://gitlab.example.com/"), config.authorize_url

    @pytest.mark.parametrize("typed", _TYPED)
    async def test_refresh_goes_to_the_app(self, typed: str) -> None:
        from app.connectors.core.base.token_service.token_refresh_service import (
            TokenRefreshService,
        )
        from app.utils.oauth_config import get_oauth_config

        service = TokenRefreshService.__new__(TokenRefreshService)
        service.logger = logging.getLogger("t")
        service._fetch_shared_oauth_config = AsyncMock(return_value=self._APP)
        auth = {"oauthConfigId": "app1", "connectorScope": "personal", "instanceUrl": typed,
                "clientId": "mine", "clientSecret": "mine", "tokenUrl": f"{typed}/oauth/token"}
        flow = await service._build_complete_oauth_config("c1", "GITLAB", auth)
        assert get_oauth_config(flow).token_url.startswith("https://gitlab.example.com/")

    async def test_refresh_with_the_persons_own_credentials_is_public_only(self) -> None:
        """An org app without credentials: the refresh falls back to the connector's own client and
        URLs, which the app does not vouch for."""
        from app.connectors.core.base.token_service.token_refresh_service import (
            TokenRefreshService,
        )
        from app.utils.oauth_config import get_oauth_config

        service = TokenRefreshService.__new__(TokenRefreshService)
        service.logger = logging.getLogger("t")
        service._fetch_shared_oauth_config = AsyncMock(return_value={**self._APP, "config": {"instanceUrl": "https://gitlab.example.com"}})
        auth = {"oauthConfigId": "app1", "connectorScope": "personal", "instanceUrl": "https://10.0.0.5",
                "clientId": "mine", "clientSecret": "mine", "tokenUrl": "https://10.0.0.5/oauth/token"}
        flow = await service._build_complete_oauth_config("c1", "GITLAB", auth)
        assert get_oauth_config(flow).public_only is True


class TestSmallAddressRules:
    @pytest.mark.parametrize("url", ["https://[abc/", "http://[::1"])
    def test_an_unparseable_address_is_a_save_problem_not_a_crash(self, url: str) -> None:
        from app.connectors.sources.azure_blob.connector import AzureBlobConnector
        from app.sources.client.http.address_guard import url_save_problem

        problem = url_save_problem(url, public_only=True)
        assert problem and url not in problem
        assert AzureBlobConnector.auth_config_problems({"authType": "ENTRA_ID", "accountUrl": url}) == [problem]
        assert url_save_problem("https://example.com", public_only=True) is None
    def test_site_local_ipv6_is_not_public(self) -> None:
        from app.utils.url_fetcher import _ip_is_blocked

        for address in ("fec0::1", "feff:ffff::1"):
            assert _ip_is_blocked(ipaddress.ip_address(address)), address
            # The deployment's network, like ULA: allowed where private addresses are.
            assert not _ip_is_blocked(ipaddress.ip_address(address), allow_private=True), address
        assert not _ip_is_blocked(ipaddress.ip_address("2606:4700::1"))

    def test_public_only_sends_no_name_to_the_proxy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.sources.client.http.address_guard import (
            AddressNotAllowedError,
            check_url_allowed,
        )

        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:3128")
        monkeypatch.setenv("PIPESHUB_PROXY_ALLOWED_HOSTS", "only-the-proxy.test")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)

        def unresolvable(*_a: object, **_k: object) -> list:
            raise socket.gaierror(socket.EAI_NONAME, "not known")

        monkeypatch.setattr(socket, "getaddrinfo", unresolvable)
        url = "https://only-the-proxy.test/"
        check_url_allowed(url)  # the deployment rule: the operator's listed name goes to the proxy
        with pytest.raises(AddressNotAllowedError):
            check_url_allowed(url, allow_private=False)


class _Built(Exception):
    """Stops the connector once it has asked for its client."""


_ATLASSIAN = [
    ("jira_cloud.connector", "JiraConnector", ("team", "personal")),
    ("jira_cloud_personal.connector", "JiraCloudPersonalConnector", ("personal",)),
    ("jira_data_center.connector", "JiraDataCenterConnector", ("team", "personal")),
    ("jira_data_center_personal.connector", "JiraDataCenterPersonalConnector", ("personal",)),
    ("confluence_cloud.connector", "ConfluenceConnector", ("team", "personal")),
    ("confluence_datacenter.connector", "ConfluenceDataCenterConnector", ("team", "personal")),
    ("confluence_datacenter_personal.connector", "ConfluenceDataCenterPersonalConnector", ("personal",)),
]


def atlassian_cases(connectors: list[tuple[str, str, tuple[str, ...]]]) -> list[object]:
    """One case per connector class and scope it serves."""
    return [pytest.param(m, c, scope, id=f"{c}-{scope}") for m, c, scopes in connectors for scope in scopes]


async def assert_client_gets_the_scope_rule(module: str, name: str, scope: str) -> None:
    """The connector builds its Jira or Confluence client with its own scope's rule."""
    import importlib

    from app.connectors.core.address_policy import public_only_for_scope
    from app.sources.client.confluence.confluence import ConfluenceClient
    from app.sources.client.jira.jira import JiraClient

    seen: list[object] = []

    async def build(*_a: object, **kwargs: object) -> None:
        seen.append(kwargs.get("public_only", "missing"))
        raise _Built

    cls = getattr(importlib.import_module(module), name)
    connector = _connector(cls, scope)
    connector.config_service.get_config = AsyncMock(
        return_value={"auth": {"authType": "API_TOKEN", "baseUrl": "https://jira.example.com", "apiToken": "pat"}},
    )
    connector._client_resilience = AsyncMock(return_value=None)
    with patch.object(JiraClient, "build_from_services", build), \
         patch.object(ConfluenceClient, "build_from_services", build):
        for builder in ("_build_jira_client", "_build_confluence_client"):
            if hasattr(connector, builder):
                with pytest.raises(_Built):
                    await getattr(connector, builder)()
                break
        else:
            with contextlib.suppress(Exception):  # init wraps the stop in its own error
                await connector.init()
    assert seen == [public_only_for_scope(scope)], f"{name} ({scope}) built its client with {seen}"


class TestAtlassianConnectorsPassTheirScope:
    """Every Jira and Confluence connector builds its client with its own scope's rule: a team
    connector keeps the deployment rule, a personal one is public only."""

    @pytest.mark.parametrize(
        ("module", "name", "scope"),
        atlassian_cases([(f"app.connectors.sources.atlassian.{m}", c, s) for m, c, s in _ATLASSIAN]),
    )
    async def test_client_gets_the_scope_rule(self, module: str, name: str, scope: str) -> None:
        await assert_client_gets_the_scope_rule(module, name, scope)
