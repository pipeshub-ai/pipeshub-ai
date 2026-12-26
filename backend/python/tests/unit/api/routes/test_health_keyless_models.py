"""A model that signs in with the server's identity is saved only after Node's call to
`/health-check/{type}` passes, so these tests go through the query service itself: its sign-in,
its admin gate and the check. Only the cloud's token and HTTP endpoints are faked.

The configurations are the ones Node posts and stores (its tests read the same file).
"""

from __future__ import annotations

import json
import socket
import socketserver
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
import pytest
from azure.core.credentials import AccessToken
from azure.identity import (
    ChainedTokenCredential,
    ManagedIdentityCredential,
    WorkloadIdentityCredential,
)
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from google.auth.credentials import Credentials
from google.auth.exceptions import RefreshError

from app import edition_config  # noqa: F401  (must load before the route modules)
from app.api.middlewares import auth as auth_module
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.routes import health
from app.query_main import app, get_initialized_container
from app.utils import cloud_identity
from app.utils.aimodels import get_embedding_model, get_generator_model

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_CASES = json.loads(
    (Path(__file__).parents[3] / "fixtures" / "ai_models" / "keyless_model_requests.json").read_text()
)
_IDS = [f"{case['provider']}-{case['modelType']}" for case in _CASES]
_SECRET = "session-secret-for-tests"
_AZURE_TOKEN = "the-servers-entra-token"
_GOOGLE_TOKEN = "the-servers-google-token"
_VECTOR = [0.1] * 8


@pytest.fixture(autouse=True)
def _no_metadata_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A failed Google lookup asks the metadata server: here there is none, whatever machine the tests run on."""
    monkeypatch.setenv("GCE_METADATA_HOST", "127.0.0.1:1")
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path))  # nor this machine's gcloud credentials
    monkeypatch.delenv("NO_GCE_CHECK", raising=False)


class _AzureIdentity:
    def get_token(self, *scopes: str, **_: object) -> AccessToken:
        return AccessToken(_AZURE_TOKEN, int(time.time()) + 3600)


class _GoogleIdentity(Credentials):
    def refresh(self, request: object) -> None:
        self.token = _GOOGLE_TOKEN


class _Cloud:
    """Azure OpenAI and Vertex AI, answering on the wire."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url.endswith("/systemone"):
            body = {"model": "m", "answers": {"is_greeting": {"noul": 0.9}}}
        elif "aiplatform" in url:
            if "generateContent" in url:
                body = {"candidates": [{"content": {"role": "model", "parts": [{"text": "hello"}]},
                                        "finishReason": "STOP"}]}
            else:
                body = {"predictions": [{"embeddings": {"values": _VECTOR, "statistics": {"token_count": 1}}}],
                        "embedding": {"values": _VECTOR}}
        elif url.split("?")[0].endswith("/embeddings"):
            body = {"object": "list", "model": "m", "usage": {"prompt_tokens": 1, "total_tokens": 1},
                    "data": [{"object": "embedding", "index": 0, "embedding": _VECTOR}]}
        else:
            body = {"id": "x", "object": "chat.completion", "created": 1, "model": "m",
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": "hello"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
        return httpx.Response(200, json=body, request=request)


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Cloud]:
    fake = _Cloud()

    async def _async(_transport: object, request: httpx.Request) -> httpx.Response:
        return fake.answer(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _async)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _t, request: fake.answer(request))
    monkeypatch.setattr(cloud_identity, "_new_azure_credential", _AzureIdentity)
    monkeypatch.setattr("google.auth.default", lambda scopes=None, **_: (_GoogleIdentity(), "example-project"))
    # DNS and the private-mode setting are not what is under test.
    monkeypatch.setattr(health, "_private_mode_refusal", AsyncMock(return_value=None))
    monkeypatch.setattr(health, "require_public_endpoint", AsyncMock(return_value=None))
    cloud_identity.reset_for_tests()
    yield fake
    cloud_identity.reset_for_tests()


class _ConfigService:
    async def get_config(self, key: str, *_: object, **__: object) -> object:
        if key == auth_module.REPLAY_STATE_KEY:
            return {"state": "done", "at": 1, "instance": "node-1"}
        if "secret" in key.lower():
            return {"jwtSecret": _SECRET, "scopedJwtSecret": "scoped-secret-for-tests"}
        return {}


@pytest.fixture
def query_service(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., TestClient]]:
    """The real app, with Node's answers about the caller stubbed: ``query_service(role=...)``."""
    container = SimpleNamespace(logger=lambda: MagicMock(), config_service=lambda: _ConfigService())
    monkeypatch.setattr(app, "container", container, raising=False)
    # The app-wide dependency that connects the stores on the first request.
    monkeypatch.setitem(app.dependency_overrides, get_initialized_container, lambda: container)
    auth_module._session_checks.clear()
    patches = []

    def _serve(role: str = "admin") -> TestClient:
        answer = AsyncMock(return_value=CallerRole(CallerRoleStatus.VALID, role))
        for target in ("app.api.middlewares.auth.fetch_caller_role", "app.api.routes.toolset_resolvers.fetch_caller_role"):
            started = patch(target, new=answer)
            started.start()
            patches.append(started)
        return TestClient(app)

    yield _serve
    for started in patches:
        started.stop()
    auth_module._session_checks.clear()


def _token(**claims: object) -> str:
    now = int(time.time())
    return jwt.encode(
        {"iat": now, "sst": now * 1000, "exp": now + 3600, "userId": "u1", "orgId": "o1", **claims},
        _SECRET, algorithm="HS256",
    )


_SESSION = {"role": "admin"}


def _post(client: TestClient, case: dict, token: str) -> httpx.Response:
    return client.post(
        f"/api/v1/health-check/{case['modelType']}",
        json={"provider": case["provider"], "configuration": case["configuration"]},
        headers={"Authorization": f"Bearer {token}"},
    )


def _expected_token(provider: str) -> str:
    return f"Bearer {_AZURE_TOKEN if provider == 'azureOpenAI' else _GOOGLE_TOKEN}"


@pytest.mark.parametrize("case", _CASES, ids=_IDS)
def test_a_keyless_model_passes_the_check_node_runs_before_saving_it(case, cloud, query_service) -> None:
    response = _post(query_service(), case, _token(**_SESSION))

    assert response.status_code == 200, response.text
    assert cloud.requests, "the provider was never called"
    assert {request.headers.get("authorization") for request in cloud.requests} == {_expected_token(case["provider"])}
    assert not any(request.headers.get("api-key") for request in cloud.requests)


@pytest.mark.parametrize("case", [c for c in _CASES if c["modelType"] != "decision"], ids=[
    f"{c['provider']}-{c['modelType']}" for c in _CASES if c["modelType"] != "decision"
])
def test_the_saved_keyless_model_is_then_used_with_the_servers_identity(case, cloud) -> None:
    entry = {"provider": case["provider"], "configuration": dict(case["configuration"])}
    if case["modelType"] == "llm":
        get_generator_model(case["provider"], entry, case["configuration"]["model"]).invoke("hi")
    else:
        get_embedding_model(case["provider"], entry, case["configuration"]["model"]).embed_query("hi")

    assert {request.headers.get("authorization") for request in cloud.requests} == {_expected_token(case["provider"])}


@pytest.mark.parametrize("case", _CASES, ids=_IDS)
def test_a_member_cannot_make_the_server_check_a_keyless_model(case, cloud, query_service) -> None:
    response = _post(query_service("member"), case, _token(role="member"))

    assert response.status_code == 403, response.text
    assert cloud.requests == []


class _NoServiceAccount(Credentials):
    """What a Google VM without a service account attached has: a lookup that works and no token."""

    def refresh(self, request: object) -> None:
        raise RefreshError("Failed to retrieve http://metadata.google.internal/: VENDORTEXT 404")


@pytest.mark.parametrize("case", [c for c in _CASES if c["provider"] == "vertexAI"], ids=["llm", "embedding"])
def test_a_google_server_without_an_identity_is_told_so(case, cloud, query_service, monkeypatch) -> None:
    monkeypatch.setattr("google.auth.default", lambda scopes=None, **_: (_NoServiceAccount(), "example-project"))

    response = _post(query_service(), case, _token(**_SESSION))

    assert response.status_code == 400, response.text
    assert response.json()["message"] == cloud_identity.NO_GOOGLE_IDENTITY
    assert "VENDORTEXT" not in response.text


@pytest.mark.parametrize(
    ("provider", "configuration"),
    [("vertexAI", {"authMethod": "serviceAccount"}), ("vertexAI", {}), ("azureOpenAI", {"authMethod": "entraId"})],
    ids=["service-account-key", "sign-in-not-saved", "azure"],
)
def test_a_refused_key_is_not_reported_as_a_server_without_an_identity(provider, configuration) -> None:
    error = RefreshError("invalid_grant: Invalid JWT Signature.")

    assert health._identity_without_a_token(error, provider, configuration) is None


@pytest.mark.parametrize("case", [c for c in _CASES if c["provider"] == "vertexAI"], ids=["llm", "embedding"])
def test_the_bulk_check_tells_a_google_server_without_an_identity_too(case, cloud, query_service, monkeypatch) -> None:
    monkeypatch.setattr("google.auth.default", lambda scopes=None, **_: (_NoServiceAccount(), "example-project"))
    monkeypatch.setattr(app.container, "retrieval_service", AsyncMock(return_value=MagicMock()), raising=False)

    response = query_service().post(
        f"/api/v1/{case['modelType']}-health-check",
        json=[{"provider": case["provider"], "configuration": case["configuration"], "isDefault": True}],
        headers={"Authorization": f"Bearer {_token(**_SESSION)}"},
    )

    assert response.status_code == 400, response.text
    assert response.json()["message"] == cloud_identity.NO_GOOGLE_IDENTITY
    assert "VENDORTEXT" not in response.text


@pytest.mark.parametrize("bulk", [False, True], ids=["per-model", "bulk"])
@pytest.mark.parametrize("case", [c for c in _CASES if c["provider"] == "vertexAI"], ids=["llm", "embedding"])
def test_a_google_lookup_that_times_out_is_a_timeout_not_a_missing_identity(
    case, bulk, cloud, query_service, monkeypatch,
) -> None:
    release = threading.Event()

    def _slow(scopes: object = None, **_: object) -> tuple[object, str]:
        release.wait(5)
        return _GoogleIdentity(), "example-project"

    monkeypatch.setattr("google.auth.default", _slow)
    monkeypatch.setattr(cloud_identity, "_GOOGLE_LOOKUP_TIMEOUT_S", 0.05)
    monkeypatch.setattr(app.container, "retrieval_service", AsyncMock(return_value=MagicMock()), raising=False)
    client = query_service()

    try:
        response = client.post(
            f"/api/v1/{case['modelType']}-health-check",
            json=[{"provider": case["provider"], "configuration": case["configuration"], "isDefault": True}],
            headers={"Authorization": f"Bearer {_token(**_SESSION)}"},
        ) if bulk else _post(client, case, _token(**_SESSION))
    finally:
        release.set()

    assert response.status_code == 504, response.text
    assert response.json()["message"] == cloud_identity.GOOGLE_LOOKUP_UNFINISHED


@pytest.fixture
def identity_endpoint(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """A managed-identity endpoint on this machine answering the status in the list, reached by the real SDK."""
    # One status for every request, or one per request with the last repeated.
    status = [503]

    class _Answer(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status.pop(0) if len(status) > 1 else status[0])
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error": "x", "error_description": "VENDORTEXT"}')

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "IDENTITY_ENDPOINT", "MSI_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AZURE_POD_IDENTITY_AUTHORITY_HOST", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(
        "azure.identity.DefaultAzureCredential",
        lambda **kwargs: ChainedTokenCredential(ManagedIdentityCredential(retry_total=0, **kwargs)),
    )
    cloud_identity.reset_for_tests()
    yield status
    cloud_identity.reset_for_tests()
    server.shutdown()


@pytest.mark.parametrize(
    ("answered", "expected", "message"),
    [
        (503, 503, cloud_identity.AZURE_IDENTITY_BUSY),
        (429, 503, cloud_identity.AZURE_IDENTITY_BUSY),
        (400, 400, cloud_identity.NO_AZURE_IDENTITY),
    ],
)
def test_a_busy_identity_endpoint_is_not_reported_as_a_server_without_an_identity(
    identity_endpoint, answered: int, expected: int, message: str,
) -> None:
    identity_endpoint[0] = answered
    token = cloud_identity.azure_token_provider("https://res.openai.azure.com/")

    with pytest.raises((cloud_identity.CloudIdentityError, cloud_identity.CloudIdentityUnavailableError)) as failed:
        token()

    assert str(failed.value) == message
    assert getattr(failed.value, "status", 400) == expected
    error = health._identity_unavailable(failed.value)
    assert (error is not None) == (expected != 400)


def test_a_busy_endpoint_is_still_reported_when_the_sdk_replays_its_answer(identity_endpoint) -> None:
    identity_endpoint[0] = 503
    token = cloud_identity.azure_token_provider("https://res.openai.azure.com/")
    with pytest.raises(cloud_identity.CloudIdentityUnavailableError):
        token()
    # MSAL answers this one from its own cache of the failure, so nothing reaches the endpoint.
    identity_endpoint[0] = 400

    with pytest.raises(cloud_identity.CloudIdentityUnavailableError):
        token()


def test_a_remembered_busy_answer_expires(identity_endpoint, monkeypatch: pytest.MonkeyPatch) -> None:
    token = cloud_identity.azure_token_provider("https://res.openai.azure.com/")
    with pytest.raises(cloud_identity.CloudIdentityUnavailableError):
        token()
    later = time.monotonic() + 3601
    monkeypatch.setattr(cloud_identity.time, "monotonic", lambda: later)

    with pytest.raises(cloud_identity.CloudIdentityError):
        token()


def test_a_definite_answer_after_a_busy_one_is_the_result(
    identity_endpoint, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One token request that the SDK retries: busy first, then refused.
    identity_endpoint[:] = [503, 400]
    monkeypatch.setattr(
        "azure.identity.DefaultAzureCredential",
        lambda **kwargs: ChainedTokenCredential(
            ManagedIdentityCredential(retry_total=1, retry_backoff_factor=0, **kwargs)
        ),
    )
    token = cloud_identity.azure_token_provider("https://res.openai.azure.com/")

    with pytest.raises(cloud_identity.CloudIdentityError) as refused:
        token()

    assert str(refused.value) == cloud_identity.NO_AZURE_IDENTITY


@pytest.mark.parametrize(
    ("said", "status"),
    [
        ("Compute Engine Metadata server unavailable. Response status: 503", 503),
        ("Status: 404 Response: no service account", 400),
    ],
    ids=["busy", "no-account"],
)
def test_a_busy_token_endpoint_is_not_a_server_without_an_identity(said: str, status: int) -> None:
    from google.auth.exceptions import TransportError

    cause = TransportError(f"Failed to retrieve the token from the Google Compute Engine metadata service. {said}")
    failed = RefreshError(cause)
    failed.__cause__ = cause
    configuration = {"authMethod": "applicationDefault"}

    identity = health._identity_without_a_token(failed, "vertexAI", configuration)
    unavailable = health._identity_unavailable(failed)

    assert (identity is None, unavailable is None) == ((True, False) if status == 503 else (False, True))


def test_a_sign_in_service_that_cannot_be_reached_is_not_a_server_without_an_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("assertion")
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        "azure.identity.DefaultAzureCredential",
        lambda **kwargs: ChainedTokenCredential(
            WorkloadIdentityCredential(
                tenant_id="tenant", client_id="client", token_file_path=str(token_file),
                authority=f"https://127.0.0.1:{port}", disable_instance_discovery=True, retry_total=0, **kwargs,
            )
        ),
    )
    cloud_identity.reset_for_tests()
    try:
        with pytest.raises(cloud_identity.CloudIdentityUnavailableError):
            cloud_identity.azure_token_provider("https://res.openai.azure.com/")()
    finally:
        cloud_identity.reset_for_tests()


@pytest.fixture
def untrusted_server(tmp_path: Path) -> Iterator[int]:
    """An https server with a certificate of its own making, as behind a private certificate authority."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(1).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "server.pem"
    pem.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture
def locked_proxy() -> Iterator[int]:
    """A proxy that wants a password."""

    class Handler(BaseHTTPRequestHandler):
        def do_CONNECT(self) -> None:
            self.send_response(407, "Proxy Authentication Required")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("stopped_by", ["certificate", "proxy"])
def test_sign_in_stopped_by_the_network_settings_is_not_reported_as_passing(
    stopped_by: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, untrusted_server: int, locked_proxy: int,
) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("assertion")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    authority = f"https://127.0.0.1:{untrusted_server}"
    if stopped_by == "proxy":
        # The name is never looked up: the proxy is asked to connect to it, and refuses.
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{locked_proxy}")
        authority = "https://login.invalid"
    monkeypatch.setattr(
        "azure.identity.DefaultAzureCredential",
        lambda **kwargs: ChainedTokenCredential(
            WorkloadIdentityCredential(
                tenant_id="tenant", client_id="client", token_file_path=str(token_file),
                authority=authority, disable_instance_discovery=True, retry_total=0, **kwargs,
            )
        ),
    )
    cloud_identity.reset_for_tests()
    try:
        with pytest.raises(cloud_identity.CloudIdentityError) as failed:
            cloud_identity.azure_token_provider("https://res.openai.azure.com/")()
    finally:
        cloud_identity.reset_for_tests()

    assert str(failed.value) == cloud_identity.AZURE_SIGN_IN_BLOCKED


@pytest.mark.parametrize("answer", [b"", b"HTTP/1.1 400 Bad Request\r\n\r\n"], ids=["closed", "not_tls"])
def test_a_handshake_that_fails_without_a_certificate_is_not_a_setting_to_change(
    answer: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            self.request.recv(1024)
            self.request.sendall(answer)

    token_file = tmp_path / "token"
    token_file.write_text("assertion")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setattr(
            "azure.identity.DefaultAzureCredential",
            lambda **kwargs: ChainedTokenCredential(
                WorkloadIdentityCredential(
                    tenant_id="tenant", client_id="client", token_file_path=str(token_file),
                    authority=f"https://127.0.0.1:{server.server_address[1]}",
                    disable_instance_discovery=True, retry_total=0, **kwargs,
                )
            ),
        )
        cloud_identity.reset_for_tests()
        try:
            with pytest.raises(cloud_identity.CloudIdentityUnavailableError):
                cloud_identity.azure_token_provider("https://res.openai.azure.com/")()
        finally:
            cloud_identity.reset_for_tests()
            server.shutdown()


def test_a_later_answer_from_sign_in_clears_an_earlier_block(monkeypatch: pytest.MonkeyPatch) -> None:
    from azure.core.exceptions import ServiceRequestError
    from azure.core.pipeline.transport import HttpRequest, RequestsTransport
    from requests.exceptions import SSLError

    outcomes = [
        ServiceRequestError("x", error=SSLError("[SSL: CERTIFICATE_VERIFY_FAILED]")),
        SimpleNamespace(status_code=401, headers={}),
    ]

    def send(self: object, request: object, **kwargs: object) -> object:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(RequestsTransport, "send", send)
    monkeypatch.setattr("azure.identity.DefaultAzureCredential", lambda **kwargs: kwargs["transport"])
    transport = cloud_identity._new_azure_credential()
    request = HttpRequest("POST", "https://login.microsoftonline.com/t/oauth2/v2.0/token")
    with pytest.raises(ServiceRequestError):
        transport.send(request)
    transport.send(request)

    assert cloud_identity._token_request.blocked is False
