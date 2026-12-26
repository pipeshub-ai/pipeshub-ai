# ruff: noqa: ANN202, B017
"""The download path of a personal connector reaches public addresses only.

Azure Blob and the S3-compatible connectors (MinIO included) hand a signed URL to
``stream_content``. That helper takes the rule from its caller: a personal connector's URL
(whose host the user typed, and whose DNS answer can change after the connector was set up)
must never reach a private address, a team connector's keeps the deployment rule. Pinned here:

* ``stream_content`` is strict unless told otherwise;
* every connector that streams through it passes a value derived from its scope (ratchet);
* the rebinding case end to end for Azure Blob and MinIO: the name answers a public address at
  init and 10.0.0.7 when the file is streamed;
* the personal MinIO client ignores HTTP(S)_PROXY, so the address check is the real one.

No real network: ``socket.connect`` is replaced and counted, ``getaddrinfo`` is faked.
"""

from __future__ import annotations

import ast
import logging
import socket
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.utils.url_fetcher import PRIVATE_ADDRESS_SWITCH_ENV

_REAL_GAI = socket.getaddrinfo
_KEY = "a2V5a2V5a2V5"
_APP = Path(__file__).resolve().parents[3] / "app"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def connects(monkeypatch: pytest.MonkeyPatch) -> list:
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


def _dns(monkeypatch: pytest.MonkeyPatch, state: dict[str, list[str]]) -> None:
    """``state[name]`` is the current answer; change it to rebind the name."""

    def gai(host: object, port: object = None, *args: object, **kwargs: object) -> list:
        name = host.decode() if isinstance(host, bytes) else host
        if name in state:
            number = int(port) if port is not None and str(port).isdigit() else 0
            out = []
            for ip in state[name]:
                if ":" in ip:
                    out.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, number, 0, 0)))
                else:
                    out.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, number)))
            return out
        if isinstance(name, str) and any(c.isalpha() for c in name) and name != "localhost":
            raise socket.gaierror(socket.EAI_NONAME, "test: no real DNS")
        return _REAL_GAI(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", gai)


def _deps(config: dict) -> tuple:
    logger = logging.getLogger("test.stream.public.only")
    logger.setLevel(logging.CRITICAL)
    processor = MagicMock()
    processor.org_id = "org-1"
    processor.initialize = AsyncMock()
    processor.get_user_by_user_id = AsyncMock(return_value=None)
    processor.base_console_url = ""
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value=config)
    return logger, processor, MagicMock(), config_service


def _record() -> MagicMock:
    record = MagicMock()
    record.id = "rec-1"
    record.record_name = "secret.txt"
    record.mime_type = "text/plain"
    record.external_record_group_id = "ctr"
    record.external_record_id = "ctr/secret.txt"
    record.is_file = True
    record.external_revision_id = None
    record.version = 0
    return record


async def _drain(response: object) -> None:
    try:
        async for _ in response.body_iterator:  # type: ignore[attr-defined]
            pass
    except Exception:
        pass


def _azure_blob(endpoint: str, scope: str):
    from app.connectors.sources.azure_blob.connector import AzureBlobConnector

    conn = f"DefaultEndpointsProtocol=http;AccountName=acct;AccountKey={_KEY};BlobEndpoint={endpoint};"
    config = {"auth": {"authType": "CONNECTION_STRING", "azureBlobConnectionString": conn}}
    return AzureBlobConnector(*_deps(config), "ab1", scope, "user-1")


def _minio(endpoint: str, scope: str):
    from app.connectors.sources.minio.connector import MinIOConnector

    config = {"auth": {"accessKey": "ak", "secretKey": "sk", "endpointUrl": endpoint, "useSsl": False, "bucket": "ctr"}}
    return MinIOConnector(*_deps(config), "m1", scope, "user-1")


class TestStreamContentTakesItsRuleFromTheCaller:
    @pytest.fixture
    def allow_private_seen(self, monkeypatch: pytest.MonkeyPatch) -> dict:
        from app.connectors.sources.web import address_guard

        seen: dict = {}

        def spy(*, allow_private: bool = False, **kwargs: object) -> object:
            seen["allow_private"] = allow_private
            raise RuntimeError("stop before any request")

        monkeypatch.setattr(address_guard, "create_guarded_session", spy)
        return seen

    @pytest.mark.parametrize(
        ("kwargs", "switch", "expected"),
        [
            ({}, None, False),  # strict by default
            ({"public_only": True}, None, False),
            ({"public_only": True}, "false", False),  # a loose deployment does not widen it
            ({"public_only": False}, None, True),  # team: the deployment rule
            ({"public_only": False}, "true", False),
        ],
    )
    async def test_the_session_is_built_with_the_rule_the_caller_asked_for(
        self, monkeypatch: pytest.MonkeyPatch, allow_private_seen: dict, kwargs: dict, switch: str | None, expected: bool
    ) -> None:
        from app.utils.streaming import stream_content

        if switch is not None:
            monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, switch)
        with pytest.raises(Exception):
            async for _ in stream_content("http://files.example.com/x", "r", "f", "c", **kwargs):
                pass
        assert allow_private_seen == {"allow_private": expected}


def _stream_content_calls() -> list[tuple[Path, ast.Call]]:
    found = []
    for path in _APP.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "stream_content" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            if name == "stream_content":
                found.append((path, node))
    return found


class TestEveryStreamCallerPassesItsScope:
    def test_the_scan_finds_the_callers(self) -> None:
        names = {path.parent.name for path, _ in _stream_content_calls()}
        assert {"azure_blob", "s3", "box"} <= names

    def test_no_call_passes_a_value_that_is_not_derived_from_a_scope(self) -> None:
        bad = []
        for path, call in _stream_content_calls():
            flag = next((k.value for k in call.keywords if k.arg == "public_only"), None)
            ok = (
                isinstance(flag, ast.Call)
                and isinstance(flag.func, ast.Name)
                and flag.func.id == "public_only_for_scope"
                and [ast.unparse(arg) for arg in flag.args] == ["self.scope"]
                and not flag.keywords
            )
            if not ok:
                bad.append(f"{path.relative_to(_APP)}:{call.lineno}")
        assert bad == [], f"stream_content called without public_only=public_only_for_scope(self.scope): {bad}"


class TestAPersonalDownloadAfterTheNameChangedReachesNothingPrivate:
    @pytest.mark.parametrize("scope", ["personal", ""])
    @pytest.mark.parametrize("kind", ["azure_blob", "minio"])
    async def test_a_stream_after_a_dns_change_is_refused_at_the_download(
        self, connects: list, monkeypatch: pytest.MonkeyPatch, kind: str, scope: str
    ) -> None:
        from fastapi import HTTPException

        from app.connectors.sources.web.address_guard import UnsafeAddressError

        state = {"files.rebind.example": ["93.184.216.34"]}
        _dns(monkeypatch, state)
        connector = (
            _azure_blob("http://files.rebind.example/acct", scope)
            if kind == "azure_blob"
            else _minio("http://files.rebind.example:9000", scope)
        )
        try:
            assert await connector.init() is True
            # The signed URL is made while the name is public; only the download sees the change.
            response = await connector.stream_record(_record())
            state["files.rebind.example"] = ["10.0.0.7"]
            connects.clear()
            with pytest.raises(HTTPException) as refused:
                async for _ in response.body_iterator:
                    pass
        finally:
            await connector.cleanup()
        assert isinstance(refused.value.__cause__, UnsafeAddressError), repr(refused.value.__cause__)
        assert connects == [], f"the stream dialled {connects}"

    async def test_a_team_azure_blob_stream_keeps_the_deployment_rule(
        self, connects: list, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _dns(monkeypatch, {"blob.corp.example": ["10.0.0.7"]})
        connector = _azure_blob("http://blob.corp.example/acct", "team")
        assert await connector.init() is True
        connects.clear()
        try:
            await _drain(await connector.stream_record(_record()))
        except Exception:
            pass
        finally:
            await connector.cleanup()
        assert [a for a in connects if a[0] == "10.0.0.7"], f"a team stream no longer reaches its LAN host: {connects}"

    async def test_a_team_minio_stream_keeps_the_deployment_rule(
        self, connects: list, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _dns(monkeypatch, {"minio.corp.example": ["10.0.0.7"]})
        connector = _minio("http://minio.corp.example:9000", "team")
        assert await connector.init() is True
        connects.clear()
        try:
            await _drain(await connector.stream_record(_record()))
        except Exception:
            pass
        finally:
            await connector.cleanup()
        assert [a for a in connects if a[0] == "10.0.0.7"], f"a team stream no longer reaches its LAN host: {connects}"


class TestMinioIgnoresTheEnvironmentProxyForAPersonalConnector:
    async def _proxies_of_the_client(self, public_only: bool, monkeypatch: pytest.MonkeyPatch) -> dict:
        from app.sources.client.minio.minio import MinIORESTClientViaAccessKey

        monkeypatch.setenv("HTTP_PROXY", "http://proxy.internal:3128")
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
        client = MinIORESTClientViaAccessKey("k", "s", "http://93.184.216.34:9000", public_only=public_only)
        async with await client.get_s3_client() as s3:
            return dict(s3._endpoint.http_session._proxy_config._proxies)

    async def test_a_personal_client_has_no_proxy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert await self._proxies_of_the_client(True, monkeypatch) == {}

    async def test_a_team_client_still_follows_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        proxies = await self._proxies_of_the_client(False, monkeypatch)
        assert proxies.get("http") == "http://proxy.internal:3128"


class TestTheOperatorAllowListDoesNotOpenAPersonalDownload:
    """WEB_CONNECTOR_ALLOWED_HOSTS lists internal hosts an operator opened to the Web connector."""

    @pytest.fixture(autouse=True)
    def _fresh_allow_list(self, monkeypatch: pytest.MonkeyPatch):
        from app.connectors.sources.web import address_guard

        monkeypatch.setenv("WEB_CONNECTOR_ALLOWED_HOSTS", "files.corp.example")
        address_guard._allowed_hosts.cache_clear()
        yield
        address_guard._allowed_hosts.cache_clear()

    async def _stream(self, url: str = "http://files.corp.example/x", **kwargs: object) -> None:
        from app.utils.streaming import stream_content

        async for _ in stream_content(url, "r", "f", "c", **kwargs):
            pass

    async def test_a_personal_download_of_a_listed_name_answering_a_private_address_is_refused(
        self, connects: list, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _dns(monkeypatch, {"files.corp.example": ["10.0.0.7"]})
        with pytest.raises(Exception):
            await self._stream(public_only=True)
        assert [a for a in connects if a[0] == "10.0.0.7"] == []

    async def test_the_default_refuses_private_hosts_too(self, connects: list, monkeypatch: pytest.MonkeyPatch) -> None:
        _dns(monkeypatch, {"files.corp.example": ["10.0.0.7"]})
        with pytest.raises(Exception):
            await self._stream()
        assert [a for a in connects if a[0] == "10.0.0.7"] == []

    async def test_a_team_download_of_a_listed_name_is_unchanged(
        self, connects: list, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The deployment blocks private addresses, so only the allowlist can let the listed host through.
        monkeypatch.setenv(PRIVATE_ADDRESS_SWITCH_ENV, "true")
        _dns(monkeypatch, {"files.corp.example": ["10.0.0.7"], "other.corp.example": ["10.0.0.8"]})
        with pytest.raises(Exception):
            await self._stream(public_only=False)
        assert [a for a in connects if a[0] == "10.0.0.7"], "a team download still reaches a listed host"
        with pytest.raises(Exception):
            await self._stream("http://other.corp.example/x", public_only=False)
        assert [a for a in connects if a[0] == "10.0.0.8"] == [], "an unlisted private host was dialled"
