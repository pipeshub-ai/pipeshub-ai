"""Keyless sign-in for Azure OpenAI and Vertex AI models: only when chosen, never as a fallback."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import httpx
import openai
import pytest
from azure.core.credentials import AccessToken
from azure.core.exceptions import ClientAuthenticationError
from google.auth.credentials import AnonymousCredentials
from google.auth.exceptions import DefaultCredentialsError

from app.services.ai_models.decision.factory import get_decision_model
from app.utils import aimodels, cloud_identity
from app.utils.aimodels import (
    CredentialsRequiredError,
    ModelSettingsError,
    embedding_config_hash,
    get_embedding_model,
    get_generator_model,
    vetted_model_configuration,
)
from app.utils.cloud_identity import CloudIdentityError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator
    from pathlib import Path

ENDPOINT = "https://res.openai.azure.com/"


@pytest.fixture(autouse=True)
def _no_metadata_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A failed Google lookup asks the metadata server: here there is none, whatever machine the tests run on."""
    monkeypatch.setenv("GCE_METADATA_HOST", "127.0.0.1:1")
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path))  # nor this machine's gcloud credentials
    monkeypatch.delenv("NO_GCE_CHECK", raising=False)


class FakeCredential:
    """Hands out tokens with a lifetime the test sets, as an Azure credential would."""

    def __init__(self, lifetime: int = 3600, error: Exception | None = None) -> None:
        self.lifetime = lifetime
        self.error = error
        self.scopes: list[str] = []

    def get_token(self, *scopes: str, **_: object) -> AccessToken:
        if self.error:
            raise self.error
        self.scopes.extend(scopes)
        return AccessToken(f"token-{len(self.scopes)}", int(time.time()) + self.lifetime)


@pytest.fixture
def azure(monkeypatch: pytest.MonkeyPatch) -> FakeCredential:
    credential = FakeCredential()
    cloud_identity.reset_for_tests()
    monkeypatch.setattr(cloud_identity, "_new_azure_credential", lambda: credential)
    for name in ("AZURE_OPENAI_API_KEY", "OPENAI_API_KEY", "AZURE_OPENAI_AD_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    yield credential
    cloud_identity.reset_for_tests()


@pytest.fixture(autouse=True)
def _fresh_identity() -> None:
    cloud_identity.reset_for_tests()
    yield
    cloud_identity.reset_for_tests()


def _azure_config(**configuration: object) -> dict:
    return {
        "provider": "azureOpenAI",
        "isDefault": True,
        "configuration": {"model": "gpt-4o", "endpoint": ENDPOINT, "deploymentName": "d", **configuration},
    }


def _vertex_config(**configuration: object) -> dict:
    return {
        "provider": "vertexAI",
        "isDefault": True,
        "configuration": {"model": "gemini-2.5-flash", "project": "p", "location": "us-central1", **configuration},
    }


def test_keyless_azure_chat_model_signs_requests_with_a_token(azure: FakeCredential) -> None:
    llm = get_generator_model("azureOpenAI", _azure_config(authMethod="entraId", apiKey="left-over"))

    assert llm.openai_api_key is None
    assert llm.azure_ad_token_provider() == "token-1"
    assert llm.root_client.api_key != "left-over"
    assert azure.scopes == ["https://cognitiveservices.azure.com/.default"]


def test_keyless_azure_embeddings_sign_requests_with_a_token(azure: FakeCredential) -> None:
    config = _azure_config(authMethod="entraId")
    config["configuration"]["model"] = "text-embedding-3-small"

    model = get_embedding_model("azureOpenAI", config)

    assert model.azure_ad_token_provider() == "token-1"


def test_an_expired_token_is_fetched_again(azure: FakeCredential) -> None:
    azure.lifetime = 1
    provider = cloud_identity.azure_token_provider(ENDPOINT)

    assert [provider(), provider()] == ["token-1", "token-2"]


async def test_the_async_provider_is_one_per_audience(azure: FakeCredential) -> None:
    first = cloud_identity.azure_async_token_provider(ENDPOINT)

    assert cloud_identity.azure_async_token_provider(ENDPOINT) is first
    assert await first() == "token-1"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://res.openai.azure.com/",
        "https://attacker.example/",
        "https://res.openai.azure.com.attacker.example/",
        "https://attacker.example/?x=.openai.azure.com",
        "https://res.openai.azure.com@attacker.example/",
        "https://openai.azure.com/",
        "",
    ],
)
def test_the_token_is_never_sent_to_a_host_that_is_not_azure(azure: FakeCredential, endpoint: str) -> None:
    with pytest.raises(CloudIdentityError):
        cloud_identity.azure_token_provider(endpoint)
    assert azure.scopes == []


def test_a_sovereign_cloud_endpoint_gets_its_own_audience(azure: FakeCredential) -> None:
    cloud_identity.azure_token_provider("https://res.openai.azure.us/")()

    assert azure.scopes == ["https://cognitiveservices.azure.us/.default"]


def test_a_refused_identity_is_reported_and_no_key_is_tried(azure: FakeCredential) -> None:
    azure.error = ClientAuthenticationError("tenant 123 detail")
    llm = get_generator_model("azureOpenAI", _azure_config(authMethod="entraId", apiKey="left-over"))

    with pytest.raises(CloudIdentityError) as refused:
        llm.azure_ad_token_provider()

    assert str(refused.value) == cloud_identity.NO_AZURE_IDENTITY


@pytest.mark.parametrize("saved", [{}, {"authMethod": "apiKey"}])
def test_a_keyed_azure_model_still_sends_its_key(azure: FakeCredential, saved: dict) -> None:
    llm = get_generator_model("azureOpenAI", _azure_config(apiKey="the-key", **saved))

    assert llm.openai_api_key.get_secret_value() == "the-key"
    assert llm.azure_ad_token_provider is None
    assert azure.scopes == []


@pytest.mark.parametrize("saved", [{}, {"authMethod": "apiKey"}, {"authMethod": ""}])
def test_a_missing_key_never_falls_back_to_the_identity(azure: FakeCredential, saved: dict) -> None:
    with pytest.raises(CredentialsRequiredError):
        get_generator_model("azureOpenAI", _azure_config(apiKey="", **saved))
    assert azure.scopes == []


@pytest.mark.parametrize("provider", ["azureOpenAI", "vertexAI"])
def test_an_unknown_auth_method_is_refused(provider: str) -> None:
    with pytest.raises(CloudIdentityError):
        vetted_model_configuration(provider, {"authMethod": "EntraID", "apiKey": "k"}, {"provider": provider})


def test_a_deployment_that_withholds_its_identity_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aimodels, "_ambient_cloud_credentials_allowed", lambda _: False)

    with pytest.raises(CredentialsRequiredError):
        get_generator_model("azureOpenAI", _azure_config(authMethod="entraId"))
    with pytest.raises(CredentialsRequiredError):
        get_generator_model("vertexAI", _vertex_config(authMethod="applicationDefault"))


def test_the_identity_policy_is_given_the_whole_stored_decision_entry(
    azure: FakeCredential, monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[dict] = []
    monkeypatch.setattr(
        "app.services.ai_models.decision.factory._ambient_cloud_credentials_allowed",
        lambda config: asked.append(config) or False,
    )
    entry = {**_azure_config(authMethod="entraId"), "modelKey": "d-1"}

    with pytest.raises(CredentialsRequiredError):
        get_decision_model("azureOpenAI", entry)

    assert asked == [{**entry, "provider": "azureOpenAI"}]


def test_keyless_vertex_uses_application_default_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    credentials = AnonymousCredentials()
    default = MagicMock(return_value=(credentials, "other-project"))
    monkeypatch.setattr("google.auth.default", default)

    llm = get_generator_model(
        "vertexAI", _vertex_config(authMethod="applicationDefault", serviceAccountJson="left over, not JSON"),
    )

    assert llm.credentials is credentials
    assert llm.project == "p"
    default.assert_called_once_with(scopes=["https://www.googleapis.com/auth/cloud-platform"])


def test_keyless_vertex_without_an_identity_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("google.auth.default", MagicMock(side_effect=DefaultCredentialsError("/secret/path")))

    with pytest.raises(CloudIdentityError) as refused:
        get_generator_model("vertexAI", _vertex_config(authMethod="applicationDefault"))

    assert str(refused.value) == cloud_identity.NO_GOOGLE_IDENTITY


@pytest.mark.parametrize("saved", [{}, {"authMethod": "serviceAccount"}])
@pytest.mark.parametrize("key", ["", "not json"])
def test_a_missing_or_bad_vertex_key_never_falls_back(
    monkeypatch: pytest.MonkeyPatch, saved: dict, key: str,
) -> None:
    default = MagicMock()
    monkeypatch.setattr("google.auth.default", default)

    with pytest.raises(ModelSettingsError):
        get_generator_model("vertexAI", _vertex_config(serviceAccountJson=key, **saved))
    default.assert_not_called()


def test_only_a_chosen_method_changes_the_embedding_config_hash() -> None:
    """An entry saved before there was a choice hashes as it did, so no install rebuilds its clients on upgrade."""
    def hashed(**configuration: object) -> str:
        return embedding_config_hash([{"provider": "azureOpenAI", "configuration": {"model": "m", **configuration}}])

    assert hashed() == hashed(authMethod=None) == hashed(authMethod="")
    assert hashed(authMethod="entraId") != hashed()


async def test_keyless_azure_decision_model_sends_a_bearer_token(azure: FakeCredential) -> None:
    model = get_decision_model("azureOpenAI", _azure_config(authMethod="entraId", apiKey="left-over"))

    assert await model._auth_headers() == {"Authorization": "Bearer token-1"}


async def test_a_keyed_azure_decision_model_sends_its_key(azure: FakeCredential) -> None:
    model = get_decision_model("azureOpenAI", _azure_config(apiKey="the-key"))

    assert await model._auth_headers() == {"api-key": "the-key"}
    assert azure.scopes == []


def test_the_direct_transport_takes_the_token_provider(azure: FakeCredential, monkeypatch: pytest.MonkeyPatch) -> None:
    from harness_core.models.transports.azure_openai import AzureOpenAITransport

    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "server-key")
    llm = get_generator_model("azureOpenAI", _azure_config(authMethod="entraId"))

    transport = AzureOpenAITransport.from_langchain_model(llm, model_name="gpt-4o")

    assert transport._client._azure_ad_token_provider is llm.azure_ad_async_token_provider


def test_a_refused_identity_wrapped_by_an_sdk_is_still_a_settings_error() -> None:
    from app.api.routes.health import _cloud_identity_problem, _is_settings_failure

    wrapped = RuntimeError("Connection error.")
    wrapped.__cause__ = CloudIdentityError(cloud_identity.NO_AZURE_IDENTITY)

    assert str(_cloud_identity_problem(wrapped)) == cloud_identity.NO_AZURE_IDENTITY
    assert _is_settings_failure(wrapped)


async def test_model_listing_under_the_identity_asks_for_no_key(azure: FakeCredential) -> None:
    from app.services.ai_models.discovery.service import ModelDiscoveryService
    from app.services.ai_models.discovery.types import DiscoveryRequest

    seen: list[dict] = []

    class Http:
        async def get_json(self, url: str, headers: dict) -> dict:
            seen.append(headers)
            return {"data": []}

    result = await ModelDiscoveryService(http=Http()).discover(
        DiscoveryRequest(provider="azureOpenAI", configuration={"endpoint": ENDPOINT, "authMethod": "entraId"}),
    )

    assert result.message in (None, "")
    assert seen == [{"Authorization": "Bearer token-1"}]


@pytest.mark.asyncio
async def test_listing_models_says_to_try_again_when_the_identity_is_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ai_models.discovery.service import ModelDiscoveryService
    from app.services.ai_models.discovery.types import (
        DiscoveryErrorCode,
        DiscoveryRequest,
    )

    def busy(_endpoint: object) -> Callable[[], Awaitable[str]]:
        async def get() -> str:
            raise cloud_identity.CloudIdentityUnavailableError(cloud_identity.AZURE_IDENTITY_BUSY, 503)

        return get

    monkeypatch.setattr("app.services.ai_models.discovery.strategies.azure_async_token_provider", busy)

    result = await ModelDiscoveryService().discover(
        DiscoveryRequest(provider="azureOpenAI", configuration={"endpoint": ENDPOINT, "authMethod": "entraId"}),
    )

    assert result.message == cloud_identity.AZURE_IDENTITY_BUSY
    assert result.error_code == DiscoveryErrorCode.UNREACHABLE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        (CloudIdentityError(cloud_identity.NO_GOOGLE_IDENTITY), "llm_not_configured"),
        (cloud_identity.CloudIdentityUnavailableError(cloud_identity.GOOGLE_LOOKUP_UNFINISHED, 504), "server_error"),
    ],
    ids=["no-identity", "unavailable"],
)
async def test_chat_shows_why_the_model_could_not_sign_in(
    problem: Exception, expected: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.agents.agent_loop.error_classification import classify_exception
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "get_model_config", AsyncMock(side_effect=problem))

    with pytest.raises(type(problem)) as raised:
        await chatbot.get_llm_for_chat(MagicMock())

    # A token is asked for inside the SDK's request too, where the SDK wraps the error in its own.
    wrapped = RuntimeError("Connection error.")
    wrapped.__cause__ = problem
    for error in (raised.value, wrapped):
        code, message = classify_exception(error)
        # The reader is a chat user: what to do, not how the server signs in.
        assert code == expected
        assert "workspace admin" in message
        assert "service account" not in message.lower()


async def _headers_sent(client: object) -> list[httpx.Headers]:
    """The headers of one request made through an OpenAI SDK client, sync or async, without a network."""
    seen: list[httpx.Headers] = []

    def answer(request: httpx.Request, **_: object) -> httpx.Response:
        seen.append(request.headers)
        return httpx.Response(200, json={"object": "list", "data": []}, request=request)

    async def answer_async(request: httpx.Request, **options: object) -> httpx.Response:
        return answer(request, **options)

    if isinstance(client, openai.AsyncOpenAI):
        client._client.send = answer_async
        await client.models.list()
    else:
        client._client.send = answer
        await asyncio.to_thread(client.models.list)
    return seen


def _azure_clients(model: object) -> list[object]:
    if hasattr(model, "root_client"):
        return [model.root_client, model.root_async_client]
    return [model.client._client, model.async_client._client]


def _build_azure(kind: str, **configuration: object) -> object:
    build = get_generator_model if kind == "chat" else get_embedding_model
    return build("azureOpenAI", _azure_config(**configuration))


@pytest.fixture
def server_azure_secrets(azure: FakeCredential, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "server-key")
    monkeypatch.setenv("AZURE_OPENAI_AD_TOKEN", "server-token")


@pytest.mark.parametrize("kind", ["chat", "embedding"])
async def test_a_keyless_azure_model_sends_nothing_from_the_server_environment(
    server_azure_secrets: None, kind: str,
) -> None:
    for client in _azure_clients(_build_azure(kind, authMethod="entraId")):
        for headers in await _headers_sent(client):
            assert "api-key" not in headers
            assert headers["authorization"].startswith("Bearer token-")


@pytest.mark.parametrize("kind", ["chat", "embedding"])
async def test_a_keyed_azure_model_sends_only_its_own_key(server_azure_secrets: None, kind: str) -> None:
    for client in _azure_clients(_build_azure(kind, apiKey="the-key")):
        for headers in await _headers_sent(client):
            assert headers["api-key"] == "the-key"
            assert "authorization" not in headers


@pytest.mark.parametrize(
    ("saved", "name", "value"),
    [({"authMethod": "entraId"}, "authorization", "Bearer token-1"), ({"apiKey": "the-key"}, "api-key", "the-key")],
)
async def test_the_direct_transport_sends_nothing_from_the_server_environment(
    server_azure_secrets: None, saved: dict, name: str, value: str,
) -> None:
    from harness_core.models.transports.azure_openai import AzureOpenAITransport

    llm = get_generator_model("azureOpenAI", _azure_config(**saved))
    transport = AzureOpenAITransport.from_langchain_model(llm, model_name="gpt-4o")

    (headers,) = await _headers_sent(transport._client)
    assert headers[name] == value
    assert ("api-key" in headers) != ("authorization" in headers)


def test_keyless_vertex_ignores_a_key_in_the_server_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud_identity.reset_for_tests()
    monkeypatch.setenv("GOOGLE_API_KEY", "server-key")
    monkeypatch.setattr("google.auth.default", MagicMock(return_value=(AnonymousCredentials(), "p")))

    llm = get_generator_model("vertexAI", _vertex_config(authMethod="applicationDefault"))

    assert llm.client._api_client.api_key is None


async def test_building_a_keyless_vertex_model_leaves_the_event_loop_free(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud_identity.reset_for_tests()
    threads: list[threading.Thread] = []
    build = aimodels.get_generator_model

    def recording(*args: object) -> object:
        threads.append(threading.current_thread())
        return build(*args)

    monkeypatch.setattr(aimodels, "get_generator_model", recording)
    monkeypatch.setattr("google.auth.default", MagicMock(return_value=(AnonymousCredentials(), "p")))

    await aimodels.get_generator_model_async("vertexAI", _vertex_config(authMethod="applicationDefault"))

    assert threads != [threading.current_thread()]


def test_the_google_identity_is_looked_up_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud_identity.reset_for_tests()
    default = MagicMock(return_value=(AnonymousCredentials(), "p"))
    monkeypatch.setattr("google.auth.default", default)

    first = cloud_identity.google_application_default_credentials()

    assert cloud_identity.google_application_default_credentials() is first
    assert default.call_count == 1
    cloud_identity.reset_for_tests()


@pytest.fixture
def metadata_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    """A metadata server on this machine, answering ``answer["status"]``, or nothing while that is None."""
    answer: dict = {"status": 503, "header": True}
    release = threading.Event()

    class _Answer(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if answer["status"] is None:
                release.wait(10)
                return
            self.send_response(answer["status"])
            if answer["header"]:
                self.send_header("Metadata-Flavor", "Google")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name in ("NO_GCE_CHECK", "GOOGLE_APPLICATION_CREDENTIALS", "GCE_METADATA_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GCE_METADATA_HOST", f"127.0.0.1:{server.server_port}")
    monkeypatch.setattr("google.auth.default", MagicMock(side_effect=DefaultCredentialsError("none")))
    cloud_identity.reset_for_tests()
    yield answer
    release.set()
    server.shutdown()
    server.server_close()
    cloud_identity.reset_for_tests()


@pytest.mark.parametrize(
    ("status", "header", "busy"),
    [(503, True, True), (429, False, True), (None, True, True), (200, False, False), (404, False, False)],
    ids=["503", "429", "no-answer", "not-a-metadata-server", "other-host"],
)
def test_a_busy_metadata_server_is_not_a_server_without_an_identity(
    metadata_server: dict, status: int | None, header: bool, busy: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    metadata_server.update(status=status, header=header)
    monkeypatch.setattr(cloud_identity, "_METADATA_PROBE_TIMEOUT_S", 0.2, raising=False)

    with pytest.raises(Exception) as failed:  # the type is what is asserted
        cloud_identity.google_application_default_credentials()

    assert isinstance(failed.value, cloud_identity.CloudIdentityError) is not busy
    assert getattr(failed.value, "status", None) == (503 if busy else None)


def test_no_metadata_server_at_all_is_a_server_without_an_identity(
    metadata_server: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    monkeypatch.setenv("GCE_METADATA_HOST", f"127.0.0.1:{port}")

    with pytest.raises(CloudIdentityError) as refused:
        cloud_identity.google_application_default_credentials()

    assert str(refused.value) == cloud_identity.NO_GOOGLE_IDENTITY


def test_looking_for_a_google_identity_is_given_up_after_a_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud_identity.reset_for_tests()
    release = threading.Event()
    lookup_ended = threading.Event()

    def hangs(**_: object) -> None:
        release.wait(30)
        lookup_ended.set()
        raise DefaultCredentialsError

    default = MagicMock(side_effect=hangs)
    monkeypatch.setattr("google.auth.default", default)
    monkeypatch.setattr(cloud_identity, "_GOOGLE_LOOKUP_TIMEOUT_S", 0.2, raising=False)
    try:
        for _ in range(3):
            with pytest.raises(cloud_identity.CloudIdentityUnavailableError) as refused:
                cloud_identity.google_application_default_credentials()
            assert str(refused.value) == cloud_identity.GOOGLE_LOOKUP_UNFINISHED
        # A second caller waits on the same lookup instead of starting another.
        assert default.call_count == 1
        # Every caller was answered while the lookup was still stalled.
        assert not lookup_ended.is_set()
    finally:
        release.set()
        cloud_identity.reset_for_tests()


def test_an_expired_google_token_is_fetched_again_by_the_vertex_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """google-auth renews the token of the one credentials object the process keeps."""
    from datetime import UTC, datetime, timedelta

    from google.auth.credentials import Credentials

    class Expiring(Credentials):
        issued = 0

        def refresh(self, request: object) -> None:
            self.issued += 1
            self.token = f"google-token-{self.issued}"
            self.expiry = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)

    monkeypatch.setattr("google.auth.default", MagicMock(return_value=(Expiring(), "p")))
    llm = get_generator_model("vertexAI", _vertex_config(authMethod="applicationDefault"))

    first = llm.client._api_client._access_token()
    second = llm.client._api_client._access_token()

    assert (first, second) == ("google-token-1", "google-token-2")


def test_an_earlier_identity_failure_is_not_the_reason_for_an_unrelated_one() -> None:
    from app.agents.agent_loop.error_classification import classify_exception
    from app.api.routes import health

    for suppress in (False, True):
        try:
            try:
                raise CloudIdentityError(cloud_identity.NO_AZURE_IDENTITY)
            except CloudIdentityError:
                if suppress:
                    raise KeyError("unrelated") from None
                raise KeyError("unrelated")  # noqa: B904 - the implicit context is the case tested
        except KeyError as e:
            assert classify_exception(e)[1] != classify_exception(CloudIdentityError("x"))[1]
            assert health._cloud_identity_problem(e) is None


@pytest.mark.parametrize("metadata_host", ["http://metadata", None])
def test_a_broken_gcloud_credentials_file_is_not_blamed_on_the_metadata_server(
    metadata_host: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """google-auth reads that file first and stops at one it cannot use, so the metadata server was never asked."""
    (tmp_path / "application_default_credentials.json").write_text("{ not json")
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    if metadata_host:
        monkeypatch.setenv("GCE_METADATA_HOST", metadata_host)
    monkeypatch.setattr(cloud_identity, "_metadata_server_may_be_there", lambda: True)

    with pytest.raises((CloudIdentityError, cloud_identity.CloudIdentityUnavailableError)) as failed:
        cloud_identity.google_application_default_credentials()

    assert str(failed.value) == cloud_identity.NO_GOOGLE_IDENTITY


def test_a_busy_metadata_server_message_names_what_to_check() -> None:
    assert "metadata.google.internal and 169.254.169.254 bypass the proxy (NO_PROXY)" in cloud_identity.GOOGLE_METADATA_BUSY


@pytest.mark.parametrize("found", ["nothing", "a_metadata_server_identity"])
def test_a_metadata_host_with_a_scheme_is_named_as_the_setting_to_change(
    found: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.auth.compute_engine import Credentials as MetadataCredentials

    def default(**_kwargs: object) -> tuple:
        if found == "nothing":
            raise DefaultCredentialsError("none")
        return MetadataCredentials(), "project"

    monkeypatch.setenv("GCE_METADATA_HOST", "http://metadata")
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setattr("google.auth.default", default)
    cloud_identity.reset_for_tests()

    with pytest.raises(cloud_identity.CloudIdentityError, match="without http://"):
        cloud_identity.google_application_default_credentials()
    assert cloud_identity._metadata_server_may_be_there() is False


@pytest.mark.parametrize(("other", "named"), [({}, True), ({"GOOGLE_APPLICATION_CREDENTIALS": "/key.json"}, False), ({"NO_GCE_CHECK": "true"}, False)])
def test_a_metadata_host_with_a_scheme_is_named_when_the_lookup_outlasts_the_wait(
    other: dict[str, str], named: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a Google VM google-auth retries the unusable address for longer than a caller waits."""
    release = threading.Event()

    def retries(**_: object) -> None:
        release.wait(30)
        raise DefaultCredentialsError("none")

    monkeypatch.setenv("GCE_METADATA_HOST", "http://metadata")
    for name in ("GOOGLE_APPLICATION_CREDENTIALS", "NO_GCE_CHECK"):
        monkeypatch.delenv(name, raising=False)
    for name, value in other.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("google.auth.default", retries)
    monkeypatch.setattr(cloud_identity, "_GOOGLE_LOOKUP_TIMEOUT_S", 0.2)
    cloud_identity.reset_for_tests()
    try:
        with pytest.raises((cloud_identity.CloudIdentityError, cloud_identity.CloudIdentityUnavailableError)) as failed:
            cloud_identity.google_application_default_credentials()
        expected = cloud_identity.GOOGLE_METADATA_HOST_WITH_SCHEME if named else cloud_identity.GOOGLE_LOOKUP_UNFINISHED
        assert str(failed.value) == expected
    finally:
        release.set()
        cloud_identity.reset_for_tests()


@pytest.mark.parametrize(("name", "value"), [("GOOGLE_APPLICATION_CREDENTIALS", "/missing.json"), ("NO_GCE_CHECK", "true")])
def test_the_metadata_host_is_not_named_when_the_metadata_server_was_not_the_way_in(
    name: str, value: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCE_METADATA_HOST", "http://metadata")
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.delenv("NO_GCE_CHECK", raising=False)
    monkeypatch.setenv(name, value)
    monkeypatch.setattr("google.auth.default", MagicMock(side_effect=DefaultCredentialsError("none")))
    cloud_identity.reset_for_tests()

    with pytest.raises(cloud_identity.CloudIdentityError) as failed:
        cloud_identity.google_application_default_credentials()

    assert "GCE_METADATA_HOST" not in str(failed.value)
