"""Keyless sign-in for AI models: Microsoft Entra ID for Azure OpenAI, application default credentials for Vertex AI.

A model uses it only when its saved ``authMethod`` says so. A key that is missing or refused never leads here.
"""

from __future__ import annotations

import asyncio
import http.client
import os
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

AUTH_METHOD_FIELD = "authMethod"
API_KEY_AUTH = "apiKey"
ENTRA_ID_AUTH = "entraId"
SERVICE_ACCOUNT_AUTH = "serviceAccount"
APPLICATION_DEFAULT_AUTH = "applicationDefault"

_KEYLESS = {"azureOpenAI": ENTRA_ID_AUTH, "vertexAI": APPLICATION_DEFAULT_AUTH}
_KEYED = {"azureOpenAI": API_KEY_AUTH, "vertexAI": SERVICE_ACCOUNT_AUTH}

_GOOGLE_CLOUD_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

# The only hosts a token for this server's identity is sent to, with the token audience of their cloud. The endpoint is
# whatever was typed into the model's settings, so anything else would hand the token to whoever it names.
_AZURE_OPENAI_HOSTS = {
    ".openai.azure.com": "https://cognitiveservices.azure.com/.default",
    ".cognitiveservices.azure.com": "https://cognitiveservices.azure.com/.default",
    ".services.ai.azure.com": "https://cognitiveservices.azure.com/.default",
    ".openai.azure.us": "https://cognitiveservices.azure.us/.default",
    ".cognitiveservices.azure.us": "https://cognitiveservices.azure.us/.default",
    ".openai.azure.cn": "https://cognitiveservices.azure.cn/.default",
    ".cognitiveservices.azure.cn": "https://cognitiveservices.azure.cn/.default",
}

NO_AZURE_IDENTITY = (
    "This server has no Microsoft Entra identity, or could not get a token with it. Set up a managed identity or "
    "workload identity for the server and give it the Cognitive Services OpenAI User role, or use an API key."
)
NO_GOOGLE_IDENTITY = (
    "This server has no Google Cloud application default credentials. Attach a service account to the VM or "
    "Kubernetes workload and give it the Vertex AI User role, or upload a service account key."
)
AZURE_IDENTITY_BUSY = (
    "Microsoft Entra ID could not give this server a token just now. The settings may be fine: try again."
)
GOOGLE_LOOKUP_UNFINISHED = (
    "Looking up this server's Google Cloud credentials did not finish in time. The settings may be fine: try again."
)
GOOGLE_METADATA_BUSY = (
    "The Google Cloud metadata server did not answer. The settings may be fine: try again. If this keeps happening, "
    "check that the server has a Google Cloud identity and that metadata.google.internal and 169.254.169.254 bypass "
    "the proxy (NO_PROXY)."
)
GOOGLE_METADATA_HOST_WITH_SCHEME = (
    "GCE_METADATA_HOST must be a host name without http:// or https://. Change it on the server."
)
AZURE_SIGN_IN_BLOCKED = (
    "This server cannot reach Microsoft sign-in: a certificate was not trusted, or the proxy asked for a password. "
    "Check the proxy and certificate authority (CA) settings."
)
AZURE_ENDPOINT_NOT_ALLOWED = (
    "Signing in with Microsoft Entra ID needs an https Azure OpenAI endpoint, such as "
    "https://<resource>.openai.azure.com/."
)


class CloudIdentityError(ValueError):
    """The model's keyless settings cannot be used. The message is written for the person who saved them."""


class CloudIdentityUnavailableError(Exception):
    """The identity could not be checked just now, which says nothing about the settings. ``status`` is the answer."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


def uses_server_identity(provider: str | None, configuration: Mapping[str, Any]) -> bool:
    """Whether the model is set to sign in with this server's identity instead of a key.

    An ``authMethod`` the provider does not have is refused, never read as either.
    """
    method = configuration.get(AUTH_METHOD_FIELD)
    if provider not in _KEYLESS or method in (None, ""):
        return False
    if method == _KEYLESS[provider]:
        return True
    if method == _KEYED[provider]:
        return False
    raise CloudIdentityError("Unknown authentication method for this model. Choose one and save the model again.")


def azure_openai_token_scope(endpoint: object) -> str:
    """The token audience for ``endpoint``; raises when the endpoint may not receive this server's token."""
    try:
        parsed = urlsplit(str(endpoint or "").strip())
        host = (parsed.hostname or "").removesuffix(".")
        plain = parsed.username is None and parsed.password is None and "\\" not in str(endpoint)
    except ValueError as e:
        raise CloudIdentityError(AZURE_ENDPOINT_NOT_ALLOWED) from e
    if parsed.scheme == "https" and plain:
        for suffix, scope in _AZURE_OPENAI_HOSTS.items():
            if host.endswith(suffix):
                return scope
    raise CloudIdentityError(AZURE_ENDPOINT_NOT_ALLOWED)


_lock = threading.Lock()
_azure_providers: dict[str, Callable[[], str]] = {}
_azure_async_providers: dict[str, Callable[[], Awaitable[str]]] = {}
# Without an identity google-auth retries the metadata server for a long time; a model build does not wait that long.
_GOOGLE_LOOKUP_TIMEOUT_S = 10.0
_METADATA_PROBE_TIMEOUT_S = 2.0


class _Identity:
    """The one Azure credential and Google lookup of this process."""

    azure_credential: Any = None
    google_lookup: Future | None = None
    azure_busy_until: float = 0.0


_identity = _Identity()


# What the identity endpoint last answered during this thread's token request: True for "try again", False for anything
# else, None when nothing reached it. The SDK reports a busy endpoint like a missing identity, with the answer dropped,
# so it has to be seen on the wire.
_token_request = threading.local()
# How long the SDK's token library (MSAL) repeats a busy answer from memory: what Retry-After asked, else this.
_REPLAYED_AT_LEAST_S = 5
_REPLAYED_AT_MOST_S = 3600


def _replayed_for(response: Any) -> float:  # noqa: ANN401
    try:
        asked = int(response.headers.get("Retry-After"))
    except (TypeError, ValueError):
        asked = _REPLAYED_AT_LEAST_S
    return min(max(asked, _REPLAYED_AT_LEAST_S), _REPLAYED_AT_MOST_S)


def _stopped_before_sign_in(e: BaseException) -> bool:
    """A certificate that is not trusted, or a proxy that wants a password: neither passes by itself. A handshake that
    fails for another reason (a closed connection, an answer that is not TLS) may pass."""
    text = str(e)
    return "CERTIFICATE_VERIFY_FAILED" in text or "Tunnel connection failed: 407" in text


def _new_azure_credential() -> Any:  # noqa: ANN401
    from azure.core.exceptions import ServiceRequestError, ServiceResponseError
    from azure.core.pipeline.transport import RequestsTransport
    from azure.identity import DefaultAzureCredential

    class _NotingTransport(RequestsTransport):
        def send(self, request: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            try:
                response = super().send(request, **kwargs)
            except (ServiceRequestError, ServiceResponseError) as e:
                # The sign-in service (https) not answering says nothing about the identity. A managed identity
                # endpoint (http, on the machine) that is not there is how a server without one looks.
                if request.url.startswith("https://"):
                    _token_request.blocked = _stopped_before_sign_in(e)
                    _token_request.busy = not _token_request.blocked
                raise
            busy = response.status_code in (408, 429) or response.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR
            _token_request.busy = busy
            _token_request.blocked = False
            _identity.azure_busy_until = time.monotonic() + _replayed_for(response) if busy else 0.0
            return response

    return DefaultAzureCredential(transport=_NotingTransport())


def azure_token_provider(endpoint: object) -> Callable[[], str]:
    """A token for each request, cached by the Azure SDK and renewed before it expires. One per process and audience."""
    from azure.identity import get_bearer_token_provider

    scope = azure_openai_token_scope(endpoint)
    with _lock:
        provider = _azure_providers.get(scope)
        if provider is None:
            if _identity.azure_credential is None:
                _identity.azure_credential = _new_azure_credential()
            get_token = get_bearer_token_provider(_identity.azure_credential, scope)

            def provider() -> str:
                from azure.core.exceptions import ClientAuthenticationError

                _token_request.busy = None
                _token_request.blocked = False
                try:
                    return get_token()
                except ClientAuthenticationError as e:
                    if _token_request.blocked:
                        raise CloudIdentityError(AZURE_SIGN_IN_BLOCKED) from e
                    # Nothing on the wire: the failure is a remembered one, so a busy answer still stands.
                    busy = _token_request.busy
                    if busy or (busy is None and time.monotonic() < _identity.azure_busy_until):
                        raise CloudIdentityUnavailableError(AZURE_IDENTITY_BUSY, HTTPStatus.SERVICE_UNAVAILABLE) from e
                    raise CloudIdentityError(NO_AZURE_IDENTITY) from e

            _azure_providers[scope] = provider
    return provider


def azure_async_token_provider(endpoint: object) -> Callable[[], Awaitable[str]]:
    """``azure_token_provider`` off the event loop: getting a token can call the metadata service.

    The same function for the same audience, so SDK clients built around it are shared.
    """
    scope = azure_openai_token_scope(endpoint)
    provider = azure_token_provider(endpoint)
    with _lock:
        get = _azure_async_providers.get(scope)
        if get is None:

            async def get() -> str:
                return await asyncio.to_thread(provider)

            _azure_async_providers[scope] = get
    return get


def _metadata_server_may_be_there() -> bool:
    """Whether a metadata server may be there, asked directly: google-auth reads one that is busy (429, 503) or slow
    like none at all. Nothing is there when its name does not resolve, nothing listens, or what answers is not a
    metadata server, as outside Google Cloud."""
    if os.environ.get("NO_GCE_CHECK") == "true":
        return False
    host = os.environ.get("GCE_METADATA_HOST") or os.environ.get("GCE_METADATA_ROOT") or "metadata.google.internal"
    # http.client, not an HTTP library: no proxy may answer for this host.
    connection = None
    try:
        connection = http.client.HTTPConnection(host, timeout=_METADATA_PROBE_TIMEOUT_S)
        connection.request("GET", "/computeMetadata/v1/instance", headers={"Metadata-Flavor": "Google"})
        answer = connection.getresponse()
        return (
            answer.status in (HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS)
            or answer.status >= HTTPStatus.INTERNAL_SERVER_ERROR
            or answer.getheader("Metadata-Flavor") == "Google"
        )
    except (TimeoutError, ConnectionResetError, http.client.RemoteDisconnected):
        return True
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        if connection is not None:
            connection.close()


def _metadata_host_has_a_scheme() -> bool:
    """google-auth puts GCE_METADATA_HOST into a URL as it is, so with ``http://`` it cannot reach the server."""
    return "://" in os.environ.get("GCE_METADATA_HOST", "")


def _metadata_server_is_asked() -> bool:
    """Whether google-auth gets as far as the metadata server. A key file named in the environment, or the credentials
    file of the gcloud command, comes first, and one that cannot be used ends the search there."""
    from google.auth import _cloud_sdk

    return (
        not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        and os.environ.get("NO_GCE_CHECK") != "true"
        and not os.path.isfile(_cloud_sdk.get_application_default_credentials_path())
    )


def _metadata_host_is_to_blame() -> bool:
    return _metadata_server_is_asked() and _metadata_host_has_a_scheme()


def _look_up_google_credentials(found: Future) -> None:
    try:
        import google.auth
        from google.auth.exceptions import DefaultCredentialsError

        try:
            credentials, _project = google.auth.default(scopes=[_GOOGLE_CLOUD_SCOPE])
        except DefaultCredentialsError as e:
            if _metadata_host_is_to_blame():
                raise CloudIdentityError(GOOGLE_METADATA_HOST_WITH_SCHEME) from e
            # A credentials file that cannot be used is a setting to fix, not a busy server.
            if _metadata_server_is_asked() and _metadata_server_may_be_there():
                raise CloudIdentityUnavailableError(GOOGLE_METADATA_BUSY, HTTPStatus.SERVICE_UNAVAILABLE) from e
            raise
        # Found by address, which the host setting does not change, so every token request would then fail.
        from google.auth.compute_engine import Credentials as MetadataCredentials

        if _metadata_host_has_a_scheme() and isinstance(credentials, MetadataCredentials):
            raise CloudIdentityError(GOOGLE_METADATA_HOST_WITH_SCHEME)
    except BaseException as e:  # handed to every caller waiting on the lookup
        found.set_exception(e)
    else:
        found.set_result(credentials)


def google_application_default_credentials() -> Any:  # noqa: ANN401
    """This server's Google credentials; google-auth renews their token as it expires.

    Looked up once per process. Callers wait at most ``_GOOGLE_LOOKUP_TIMEOUT_S`` and share one lookup; only a lookup
    that failed is started again.
    """
    from google.auth.exceptions import DefaultCredentialsError

    with _lock:
        lookup = _identity.google_lookup
        if lookup is None or (lookup.done() and lookup.exception() is not None):
            lookup = _identity.google_lookup = Future()
            threading.Thread(target=_look_up_google_credentials, args=(lookup,), daemon=True).start()
    try:
        return lookup.result(timeout=_GOOGLE_LOOKUP_TIMEOUT_S)
    except FutureTimeoutError as e:
        # google-auth retries an address it cannot use for longer than the wait here.
        if _metadata_host_is_to_blame():
            raise CloudIdentityError(GOOGLE_METADATA_HOST_WITH_SCHEME) from e
        # The lookup runs on and may yet succeed.
        raise CloudIdentityUnavailableError(GOOGLE_LOOKUP_UNFINISHED, HTTPStatus.GATEWAY_TIMEOUT) from e
    except DefaultCredentialsError as e:
        raise CloudIdentityError(NO_GOOGLE_IDENTITY) from e


def reset_for_tests() -> None:
    _azure_providers.clear()
    _azure_async_providers.clear()
    _identity.azure_credential = None
    _identity.google_lookup = None
    _identity.azure_busy_until = 0.0
