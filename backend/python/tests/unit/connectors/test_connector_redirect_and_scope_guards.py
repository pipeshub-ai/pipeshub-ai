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
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from aiobotocore.config import AioConfig

import app.connectors.sources.web.address_guard as web_guard
import app.sources.client.azure.azure_blob as azure_blob
import app.sources.client.minio.minio as minio_client
from app.utils.url_fetcher import PRIVATE_ADDRESS_SWITCH_ENV

if TYPE_CHECKING:
    from collections.abc import Iterator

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

            do_HEAD = do_GET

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
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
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
    for module in (minio_client, azure_blob):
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
