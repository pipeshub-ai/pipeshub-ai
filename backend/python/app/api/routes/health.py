import asyncio
import inspect
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import nullcontext
from http import HTTPStatus
from logging import Logger
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request  #type: ignore
from fastapi.responses import JSONResponse  #type: ignore
from google.auth.exceptions import RefreshError, TransportError
from langchain_core.embeddings import Embeddings  #type: ignore
from langchain_core.language_models.chat_models import BaseChatModel  #type: ignore
from langchain_core.messages import BaseMessage, HumanMessage  #type: ignore
from langchain_core.tools import StructuredTool  #type: ignore
from pydantic import BaseModel, Field

from app.agent_loop_lib.transport.provider_conflicts import is_api_shape_conflict
from app.agents.agent_loop.langchain_transport import responses_api_copy
from app.api.middlewares.auth import deny_service_tokens
from app.config.constants.service import config_node_constants
from app.core import org_context
from app.services.ai_models.decision import PredicateQuestion, get_decision_model
from app.services.model_identity.boundary import principal_from_request_user
from app.services.model_identity.errors import policy_error_from_exception
from app.services.model_identity.runtime import call_scope
from app.services.model_identity.workload import Workload
from app.services.vector_db.collections import CollectionType
from app.utils.aimodels import (
    CredentialsRequiredError,
    ImageGenerationProvider,
    LLMProvider,
    ModelSettingsError,
    STTProvider,
    TTSProvider,
    configured_region,
    custom_effort_problem,
    get_default_embedding_model,
    get_embedding_model,
    get_generator_model,
    get_image_generation_model,
    get_stt_model,
    get_tts_model,
    iter_model_names,
    model_custom_reasoning_effort,
    model_default_reasoning_effort,
    openai_async_client_kwargs,
    require_public_endpoint,
)
from app.utils.cloud_identity import (
    APPLICATION_DEFAULT_AUTH,
    GOOGLE_METADATA_BUSY,
    NO_GOOGLE_IDENTITY,
    CloudIdentityError,
    CloudIdentityUnavailableError,
)
from app.utils.embedding_model_name import normalize_embedding_model_name
from app.utils.error_class import classify_error, error_text
from app.utils.llm import embedding_identity
from app.utils.log_redaction import redact_error_for_log
from app.utils.model_egress import EndpointRefused
from app.utils.openai_hosts import (
    endpoint_path_problem,
    endpoint_with_v1,
    is_openai_api_url,
    openai_wrong_host,
    openai_wrong_host_message,
)
from app.utils.refused_effort import accepted_efforts, without_substitutes
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import (
    bedrock_access_denied_cause,
    provider_denied_model,
    provider_error_code,
    provider_response_status,
)
from app.web.deadline import Deadline
from app.web.errors import (
    AuthFailed,
    Blocked,
    NotConfigured,
    QuotaExceeded,
    RateLimited,
    TimedOut,
    UnknownProvider,
    UpstreamError,
    WebError,
)
from app.web.health import check_provider, provider_name
from harness_core.models.capabilities import model_capabilities


async def _bind_health_check_identity(request: Request) -> AsyncIterator[None]:
    """Bind the admin as the caller. The projector sends admin workloads as the service, so a probe never spends a person's gateway budget."""
    user = getattr(request.state, "user", None)
    container = getattr(request.app, "container", None)
    config_service = container.config_service() if container is not None else None
    # Imported here: edition_services pulls in connector and graph code.
    from app.ai_mode.runtime import remember_config_service
    from app.edition_services import bind_request_org_root

    if config_service is not None:
        remember_config_service(config_service)
    await bind_request_org_root(config_service)
    async with call_scope(
        principal_from_request_user(user if isinstance(user, dict) else None),
        Workload.HEALTH_CHECK,
        config_service=config_service,
        container=container,
    ):
        yield


router = APIRouter(dependencies=[Depends(deny_service_tokens), Depends(_bind_health_check_identity)])

# Cloud LLM health checks call external APIs; local runtimes do not need egress.
_LOCAL_LLM_PROVIDERS = frozenset({"ollama", "lmStudio"})
_OUTBOUND_PROBE_URL = "https://1.1.1.1/"
_OUTBOUND_PROBE_TIMEOUT_S = 5.0

# Model types `/health-check/{model_type}` can actually verify. Anything else
# is rejected rather than reported healthy -- Node's model-type validator is
# wider than this set (`ocr`, `slm`, `reasoning`, `multiModal`), and a type
# that falls through would register a model nothing had checked.
SUPPORTED_HEALTH_CHECK_TYPES = frozenset({"llm", "embedding", "imageGeneration", "tts", "stt", "decision"})

# Deadline for one test search per provider.
_WEB_SEARCH_HEALTH_TIMEOUTS_S = {
    "duckduckgo": 20.0,
    "serper": 33.0,
    "tavily": 33.0,
    "exa": 33.0,
}


def _llm_health_check_needs_outbound(provider: str, configuration: dict[str, Any]) -> bool:
    """Whether a failed connection is worth explaining by trying the public internet: never for a model whose
    endpoint is on this machine or a private network (``locality.endpoint_is_local``, the one classifier)."""
    from app.ai_mode.locality import endpoint_is_local
    from app.ai_mode.provider_targets import target_address

    address = target_address("llm", provider, configuration)
    if address:
        return not (isinstance(address, str) and endpoint_is_local(address))
    return provider not in _LOCAL_LLM_PROVIDERS


def _log_health_failure(logger: logging.Logger, exc: BaseException, msg: str, *args: object) -> None:
    """A provider that is busy or down, or settings the admin has to fix, is answered to the admin
    and logged as a WARNING; a failure classed as PipesHub's own stays an ERROR."""
    log = logger.error if classify_error(exc) == "internal" else logger.warning
    log(msg, *args)


def _refused_endpoint(exc: BaseException) -> EndpointRefused | None:
    """The deployment's own refusal to dial the model endpoint, wherever an SDK wrapped it."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, EndpointRefused):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _looks_like_connectivity_error(exc: BaseException) -> bool:
    # A provider that answered was reached, whatever its text says ("upstream connection refused" on a 502).
    if provider_response_status(exc) is not None:
        return False
    # SDKs wrap the socket error: openai.APIConnectionError("Connection error.") from httpx.ConnectError.
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if _is_connectivity_error(current):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _timed_out(exc: BaseException) -> bool:
    """Whether a call that reached no answer ran out of time (as opposed to being refused a connection)."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (httpx.TimeoutException, TimeoutError, asyncio.TimeoutError)) or (
            _from_provider_sdk(current) and "timeout" in type(current).__name__.lower()
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def _is_connectivity_error(exc: BaseException) -> bool:
    if isinstance(
        exc,
        # Not bare OSError: a missing local model file is one too, and is no network fault.
        (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError, ConnectionError, socket.gaierror),
    ):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "connection refused",
            "connecterror",
            "connect timeout",
            "connection timed out",
            "failed to establish",
            "name or service not known",
            "nameresolutionerror",
            "network is unreachable",
            "temporary failure in name resolution",
            "max retries exceeded",
            "all connection attempts failed",
        )
    )


_NAME_RESOLUTION_TOKENS = (
    # The wording of the guarded dialers (model_egress, ai_mode.guard), which not every lookup failure chains a gaierror to.
    "does not resolve",
    "name or service not known",
    "nameresolutionerror",
    "getaddrinfo",
    "nodename nor servname provided",
)
# A lookup that ran out of time (both guarded dialers' wording) or that the resolver failed for now (EAI_AGAIN).
_LOOKUP_UNFINISHED_TOKENS = (
    "timed out looking up",
    "temporary dns failure",
    "temporary failure in name resolution",
)
_LOOKUP_UNFINISHED_DETAIL = (
    "The hostname in these settings could not be looked up just now, so no connection was attempted. "
    "The name may be right: check that DNS answers where PipesHub runs, then try again."
)


def _name_lookup_unfinished(exc: BaseException) -> bool:
    """Whether the hostname's lookup timed out or failed for now. The name may be right, so advice about its
    spelling is wrong, and no port was dialled, so advice about a firewall or the server is wrong too."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, socket.gaierror) and current.errno == socket.EAI_AGAIN:
            return True
        if any(token in str(current).lower() for token in _LOOKUP_UNFINISHED_TOKENS):
            return True
        current = current.__cause__ or current.__context__
    return False


def _name_resolution_failed(exc: BaseException) -> bool:
    """Whether the endpoint's hostname never resolved, as opposed to resolving and then refusing the connection.

    The two have different fixes: a name that is wrong or unknown here, versus a server that is down or
    firewalled off at an address that is fine. Also true of a lookup that only failed for now, so ask
    ``_name_lookup_unfinished`` first.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, socket.gaierror):
            return True
        if any(token in str(current).lower() for token in _NAME_RESOLUTION_TOKENS):
            return True
        current = current.__cause__ or current.__context__
    return False


def _connect_timed_out(exc: BaseException) -> bool:
    """Whether the call ran out of time before any connection was made, as opposed to connecting and then
    waiting on a slow model. Packets dropped by a firewall look like this; a refused connection does not."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        # By name as well: httpcore's and urllib3's are separate classes from httpx's.
        if isinstance(current, httpx.ConnectTimeout) or type(current).__name__ in ("ConnectTimeout", "ConnectTimeoutError"):
            return True
        current = current.__cause__ or current.__context__
    return False


async def _probe_outbound_connectivity(timeout: float = _OUTBOUND_PROBE_TIMEOUT_S) -> bool:
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.get(_OUTBOUND_PROBE_URL)
            return response.status_code < 600
    except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError, OSError):
        return False


def _outbound_connectivity_error_response(
    provider: str,
    model_name: str,
) -> JSONResponse:
    message = (
        "Cannot reach cloud LLM providers from PipesHub. "
        "The container may not have outbound internet access. "
        "Cloud LLMs and external connectors require container egress; "
        "air-gapped installs should use local models (Ollama, LM Studio). "
        "See deployment/docker-compose/ADVANCED_DEPLOYMENT.md#container-outbound-connectivity."
    )
    return JSONResponse(
        status_code=500,
        content={
            "status": "error",
            "message": message,
            "details": {
                "error_code": "outbound_connectivity",
                "provider": provider,
                "model": model_name,
            },
        },
    )


def _is_collection_not_found_error(exc: Exception) -> bool:
    """Return True when *exc* indicates the collection/index does not exist yet."""
    msg = str(exc).lower()
    if any(
        token in msg
        for token in ("not found", "doesn't exist", "does not exist", "404", "index_not_found")
    ):
        return True
    status = getattr(exc, "status_code", None)
    if status == 404:
        return True
    try:
        import grpc  # type: ignore

        code_fn = getattr(exc, "code", None)
        if callable(code_fn) and code_fn() == grpc.StatusCode.NOT_FOUND:
            return True
    except Exception:
        pass
    return False


def _extract_error_message(e: Exception) -> str:
    """Extract a clean, user-facing message from API SDK exceptions.

    Handles OpenAI/Azure, Anthropic, and similar SDKs that embed a nested
    ``body`` dict with the real error text.
    """
    # OpenAI / Azure OpenAI SDK errors (openai.APIStatusError subclasses)
    body = getattr(e, "body", None)
    if isinstance(body, dict):
        nested = body.get("error")
        if isinstance(nested, dict):
            msg = nested.get("message")
            if msg:
                return str(msg)
        if body.get("message"):
            return str(body["message"])

    # Anthropic SDK errors
    if hasattr(e, "message") and isinstance(getattr(e, "message"), str):
        msg = getattr(e, "message")
        if msg and msg != str(e):
            return msg

    return str(e)

_SETUP_NEXT_STEP = "Check the API key, model name and endpoint, then try again."


def _provider_display_name(provider: str | None) -> str:
    from app.config.ai_models.providers import ai_model_registry

    meta = ai_model_registry.get_provider(provider) if provider else None
    return (meta or {}).get("name") or provider or "the provider"


# Failure messages are fixed text. A hosted provider's own API answer is appended to them, filtered,
# masked and capped (``_provider_reason``), because without it an admin cannot tell a quota from a
# wrong key. Everything else -- PipesHub's exceptions, library errors, a self-hosted endpoint's
# answer, which can carry a traceback or an internal host -- goes to the log only.
EMBEDDING_UNAVAILABLE_MESSAGE = (
    "The embedding model couldn't start. Check it in Workspace > AI Models, then try again."
)
# `get_embedding_model` built nothing from the configs the admin sent.
_EMBEDDING_SETTINGS_INVALID = "Check the embedding model's settings: a required field is missing or not valid."
_MODEL_NAME_MISSING = "Enter a model name, then try again."
# The route's last resort: the exception's class name is ours, not the admin's, so it stays in the log.
HEALTH_CHECK_FAILED_MESSAGE = (
    "We couldn't test this model. Try again; if it keeps failing, check the AI service logs."
)

_PROVIDER_REASON_MAX_CHARS = 300
_CREDENTIAL_NAME_PARTS = ("key", "secret", "token", "password", "credential")
# Providers whose errors come from the vendor's own public API, keyed as `_normalize_provider_key` writes them.
_HOSTED_PROVIDER_KEYS = frozenset(
    {"openai", "azureopenai", "azureai", "anthropic", "gemini", "vertexai", "bedrock"}
)
# The SDKs those providers answer through; an exception from any other package is not their answer.
_PROVIDER_SDK_PACKAGES = ("openai", "anthropic", "google", "botocore", "azure")
# Also a local file path: google-auth's "File <path> was not found", an absolute path to a file (last segment has an
# extension) or under a system root, or a Windows drive path. API paths such as /v1/chat/completions or /app/usage stay.
_INTERNAL_TEXT = re.compile(
    r"traceback|\bfile \"|\blocalhost\b|\.(?:internal|local|lan|svc|corp|intranet)\b"
    r"|\bfile \S+ (?:was not found|does not exist)"
    r"|(?<![\w/.:])(?:/[\w.-]+)*/[\w.-]*\.[a-z][a-z0-9]{0,5}(?![\w.-])"
    r"|(?<![\w/.:])/(?:home|root|etc|var|tmp|usr|opt|srv|proc|run|mnt|Users)/|\b[a-z]:[\\/](?!/)",
    re.IGNORECASE,
)
# Candidate IP literals, v4 or v6 (bracketed or with a port); `ipaddress` decides which are addresses.
_ADDRESS_CANDIDATE = re.compile(r"[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*:[0-9A-Fa-f:.%]*|\b\d{1,3}(?:\.\d{1,3}){3}\b")
# The endpoint hosts at which an answer is still the vendor's: OpenAI's API and Azure's public clouds.
_AZURE_HOST_SUFFIXES = (".azure.com", ".azure.us", ".azure.cn")


def _names_internal_address(text: str) -> bool:
    for match in _ADDRESS_CANDIDATE.findall(text):
        candidate = match.strip(".").removesuffix(":").split("%", 1)[0]
        for literal in (candidate, candidate.rsplit(":", 1)[0]):
            try:
                address = ipaddress.ip_address(literal)
            except ValueError:
                continue
            if not address.is_global:
                return True
            break
    return False


def _answers_from_vendor(provider_key: str, configuration: object) -> bool:
    """Whether a call with these settings is answered by the vendor's API, not a server run by the deployment's own administrator.

    The native OpenAI and Azure providers take an endpoint; pointed at a gateway or a self-hosted
    server, the SDK error is that server's answer.
    """
    endpoint = configuration.get("endpoint") if isinstance(configuration, dict) else None
    if not isinstance(endpoint, str) or not endpoint.strip():
        return True
    endpoint = endpoint.strip()
    if provider_key == "openai":
        return is_openai_api_url(endpoint)
    if provider_key in ("azureopenai", "azureai"):
        try:
            host = (urlparse(endpoint if "//" in endpoint else f"//{endpoint}").hostname or "").rstrip(".")
        except ValueError:
            return False
        return host.endswith(_AZURE_HOST_SUFFIXES)
    return True


def _from_provider_sdk(exc: BaseException) -> bool:
    module = type(exc).__module__ or ""
    return any(module == package or module.startswith(package + ".") for package in _PROVIDER_SDK_PACKAGES)


def _provider_reason(e: BaseException, model_config: dict, *, policy_refusal: bool = False) -> str | None:
    """A hosted provider's own words for a failed model call, safe to show the admin who configured it.

    Taken from the first exception in the chain that the provider's SDK raised, and only for a hosted
    provider. Text that reads as a traceback or names an internal host or private address is dropped;
    URLs, account ids, known key shapes and every credential value in these settings are masked, and
    the text is capped.
    """
    provider_key = _normalize_provider_key(model_config.get("provider"))
    # A gateway's budget or access refusal is policy wording written to be read ("budget exceeded: 100.0 >= 100.0
    # dollars"), so it is quoted whatever endpoint sent it. Any other text from a self-hosted server stays in the log.
    if not policy_refusal:
        if provider_key not in _HOSTED_PROVIDER_KEYS:
            return None
        if not _answers_from_vendor(provider_key, model_config.get("configuration")):
            return None
    seen: set[int] = set()
    current: BaseException | None = e
    text = ""
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if _from_provider_sdk(current):
            text = " ".join(_extract_error_message(current).split())  # type: ignore[arg-type]
            if text:
                break
        current = current.__cause__ or current.__context__
    if not text or _INTERNAL_TEXT.search(text) or _names_internal_address(text):
        return None
    configuration = model_config.get("configuration")
    if isinstance(configuration, dict):
        for name, value in configuration.items():
            if (
                isinstance(value, str) and len(value) >= 4
                and any(part in str(name).lower() for part in _CREDENTIAL_NAME_PARTS)
            ):
                text = text.replace(value, "[REDACTED]")
    text = redact_error_for_log(text, max_len=len(text))
    if len(text) > _PROVIDER_REASON_MAX_CHARS:
        text = text[: _PROVIDER_REASON_MAX_CHARS - 1].rstrip() + "…"
    return text or None


def _failure_reason(e: BaseException, model_config: dict) -> tuple[str | None, str | None]:
    """``(quoted, shown)``: the words the message quotes, and the reason sent beside it in ``details``.

    ``quoted`` is the provider's own words (``_provider_reason``), or a gateway's policy refusal in its own words from
    any endpoint. ``shown`` is that, else, for an endpoint that answered with a status, that status alone: the text of a
    self-hosted server stays in the log. A failure of our own has neither."""
    policy = policy_error_from_exception(e)
    quoted = _provider_reason(e, model_config, policy_refusal=policy is not None and not policy.retryable)
    if quoted:
        return quoted, quoted
    status = provider_response_status(e)
    return None, (f"the server answered HTTP {status}" if status is not None else None)


def _with_provider_reason(message: str, provider: str | None, reason: str | None) -> str:
    if not reason:
        return message
    return f"{message} {_provider_display_name(provider)} said: \"{reason}\""


def _http_exception_response(he: HTTPException) -> JSONResponse:
    """An ``HTTPException`` raised inside a check, as the JSON body the Node API reads its reason from.

    A plain-text ``detail`` is wrapped: sent bare, it is a JSON string with no ``message`` to read.
    """
    detail = he.detail
    if not isinstance(detail, dict):
        detail = {"status": "error", "message": str(detail)}
    return JSONResponse(status_code=he.status_code, content=detail)


def _embedding_change_refused(error: str, code: str, *, with_timestamp: bool = True) -> HTTPException:
    """A 503 for an embedding-model change that could not be validated or applied. The body carries the sentence the admin
    reads and the same sentence as ``details.reason`` with a machine ``details.error_code``, which is the shape the Node API
    relays as ``error.reason`` and ``error.reasonCode``."""
    detail: dict = {
        "status": "not healthy",
        "error": error,
        "details": {"error_code": code, "reason": error[:_PROVIDER_REASON_MAX_CHARS]},
    }
    if with_timestamp:
        detail["timestamp"] = get_epoch_timestamp_in_ms()
    return HTTPException(status_code=503, detail=detail)


def _model_setup_failed_message(kind: str, provider: str | None) -> str:
    return f"Couldn't connect to {_provider_display_name(provider)} with these {kind} settings. {_SETUP_NEXT_STEP}"


# Provider answers that mean the settings are wrong, so the admin has to change them.
_REJECTED_SETTINGS_CODES = frozenset({"auth_error", "model_not_found", "invalid_request", "request_too_large"})


def _rejected_settings_message(
    code: str, kind: str, model_config: dict, model: str, exc: BaseException | None = None,
) -> str:
    provider = _provider_display_name(model_config.get("provider"))
    configuration = model_config.get("configuration") or {}
    name = configuration.get("modelFriendlyName") or model_config.get("modelFriendlyName") or model or kind
    wrong_host = openai_wrong_host(exc) if code == "auth_error" else None
    if wrong_host is not None:
        return openai_wrong_host_message(wrong_host, configuration.get("endpoint"), f"the API key for {name}")
    if _normalize_provider_key(model_config.get("provider")) == "bedrock":
        from app.utils.aimodels import (
            bedrock_inference_profile_hint,
            bedrock_is_openai_gpt,
        )

        profiles = bedrock_inference_profile_hint(model)
        if profiles and code in ("invalid_request", "model_not_found"):
            return (
                f"Bedrock only serves \"{model}\" through a cross-Region inference profile. "
                f"Change the model name to {profiles} in Workspace > AI Models, then try again."
            )
        if code == "auth_error":
            cause = bedrock_access_denied_cause(exc)
            if cause == "credentials":
                return (
                    f"AWS rejected the credentials for {name}: the access key, secret key or "
                    "session token is wrong or has expired. Check them in Workspace > AI Models, "
                    "or the server's IAM role when no key is set, then try again."
                )
            if cause == "account":
                return (
                    f"AWS hasn't enabled {name} for this AWS account. IAM permissions can't fix "
                    "this: ask AWS Support to enable the model for the account and Region, "
                    "or choose another model."
                )
            if cause == "marketplace":
                return (
                    f"AWS couldn't complete the AWS Marketplace subscription for {name}, "
                    "usually because the account has no valid payment method. Fix billing in "
                    "the AWS console, wait a few minutes, then try again. IAM permissions "
                    "can't fix this."
                )
            if cause == "other":
                return (
                    f"Bedrock denied access to {name}. Check the model's access, billing and "
                    "account status in the Amazon Bedrock console, then try again."
                )
            if cause == "scp":
                return (
                    f"An AWS Organizations service control policy blocks {name}. Ask your AWS "
                    "Organizations administrator to allow Bedrock for this account, then try again."
                )
            extra = (
                " OpenAI GPT models also need that permission on the account's default project "
                "(arn:aws:bedrock:<region>:<account-id>:project/default)."
                if bedrock_is_openai_gpt(model) else ""
            )
            return (
                f"Bedrock denied access to {name}. Make sure the access key, or the server's IAM "
                f"role when no key is set, allows bedrock:InvokeModel and "
                f"bedrock:InvokeModelWithResponseStream on this inference profile and on the "
                f"foundation model in every Region the profile routes to "
                f"(arn:aws:bedrock:*::foundation-model/...).{extra}"
            )
    if code == "auth_error" and exc is not None and provider_denied_model(exc):
        # The key is fine: reading this as a rejected key sent admins to rotate a working one.
        return (
            f"{provider} won't let this API key use the model \"{model}\", or has no model by that name. "
            "Enter the model name exactly as the proxy lists it (not a display name) and check that this "
            "key may call it, then try again."
        )
    if code == "auth_error":
        return (
            f"The API key for {name} was rejected by {provider}. "
            "Check the key in Workspace > AI Models, then try again."
        )
    if code == "model_not_found":
        # A bare 404 can also mean a wrong endpoint path (an OpenAI-compatible base URL without /v1).
        return (
            f"{provider} couldn't find the model \"{model}\" at this endpoint. "
            "Check the model name (or deployment name) and the endpoint address "
            "in Workspace > AI Models, then try again."
        )
    return (
        f"{provider} refused these {kind} settings. Check the model name and its options "
        "(such as reasoning effort or context length), then try again."
    )


def _provider_answer(e: Exception) -> str:
    """The text the server answered: its body's string values, without the SDK's ``Error code: 404 -`` prefix or the
    body's JSON keys, either of which would match a model named ``code``."""
    body = getattr(e, "body", None)
    if body is None:
        return str(e)

    def text(value: object) -> str:
        if isinstance(value, dict):
            value = list(value.values())
        if isinstance(value, list):
            return " ".join(text(item) for item in value)
        return value if isinstance(value, str) else ""

    return text(body)


def _names_model(answer: str, model: str | None) -> bool:
    """Whether the answer names the model as a whole name: a model ``t`` is not named by "Not Found"."""
    return bool(model) and re.search(rf"(?<![a-z0-9]){re.escape(model.lower())}(?![a-z0-9])", answer.lower()) is not None


async def _model_setup_failed_response(
    kind: str, model_config: dict, model: str, e: Exception,
) -> JSONResponse:
    """What a failed model check returns: 400 when the admin has to change something, 502 when the
    provider failed, 500 otherwise.

    A wrong key, model name or endpoint, or an exhausted quota, is the admin's to fix, so it must not
    read as a PipesHub fault; the dialog shows the message of a 4xx verbatim. Every message ends with
    the provider's own words (``_provider_reason``); callers log ``e`` in full.
    """
    provider = model_config.get("provider")
    configuration = model_config.get("configuration") or {}
    if not isinstance(configuration, dict):
        configuration = {}
    if isinstance(e, CredentialsRequiredError):
        return _config_error(str(e), model_config, model, error_code="credentials_required")
    if isinstance(e, ModelSettingsError):
        return _config_error(str(e), model_config, model, error_code="invalid_settings")
    if (unavailable := _identity_unavailable(e)) is not None:
        return JSONResponse(
            status_code=unavailable.status,
            content={
                "status": "error",
                "message": str(unavailable),
                "details": {"provider": provider, "model": model, "error_code": "identity_unavailable"},
            },
        )
    # The token is fetched inside the SDK's request, so it may be wrapped in the SDK's own error.
    if (identity := _cloud_identity_problem(e) or _identity_without_a_token(e, provider, configuration)) is not None:
        return _config_error(str(identity), model_config, model, error_code="invalid_settings")
    if (refused := _refused_endpoint(e)) is not None:
        # An EndpointRefused is a ConnectError, so it would otherwise read as "couldn't reach": the
        # admin would check a network that was never tried, and the reason was only in the log.
        # Its text names the endpoint as typed in these settings, never the addresses it resolved to.
        return _config_error(
            f"PipesHub didn't call this endpoint. {refused} "
            "Use an address PipesHub can reach over the internet.",
            model_config, model, error_code="endpoint_not_allowed",
        )
    reason, shown = _failure_reason(e, model_config)
    name = configuration.get("modelFriendlyName") or model_config.get("modelFriendlyName") or model or kind
    code = "model_not_found" if isinstance(e, ModelNotListedError) else provider_error_code(e)
    if code in _REJECTED_SETTINGS_CODES:
        # A server that has the route but not the model names the model; a bare "Not Found" is a route it doesn't have.
        v1 = (
            endpoint_with_v1(provider, configuration.get("endpoint"))
            if code == "model_not_found" and not isinstance(e, ModelNotListedError)
            and not _names_model(_provider_answer(e), model)
            else None
        )
        return _config_error(
            _with_provider_reason(_rejected_settings_message(code, kind, model_config, model, e), provider, reason),
            model_config, model, error_code=code, reason=shown,
            **({_V1_ENDPOINT: v1} if v1 else {}), **({"listed": False} if isinstance(e, ModelNotListedError) else {}),
        )
    # A model on this machine or network that never accepted the connection is unreachable, not slow:
    # "try again" cannot help, so it is answered below with what blocks a connection instead.
    # A lookup that timed out is a connect timeout too, but it never dialled the port: it stays a timeout.
    lookup_unfinished = _name_lookup_unfinished(e)
    never_connected = (
        _connect_timed_out(e)
        and not lookup_unfinished
        and not _llm_health_check_needs_outbound(provider or "", configuration)
    )
    if _timed_out(e) and not never_connected:
        if lookup_unfinished:
            timeout_message = (
                f"Couldn't reach {_provider_display_name(provider)} at the endpoint in these settings. "
                f"{_LOOKUP_UNFINISHED_DETAIL}"
            )
        else:
            timeout_message = (
                f"{_provider_display_name(provider)} did not answer the test call for {name} in time. "
                "The settings may be fine: try again, and check that the endpoint is up and not overloaded."
            )
        return JSONResponse(
            status_code=504,
            content={
                "status": "error",
                "message": _with_provider_reason(timeout_message, provider, reason),
                "details": {"provider": provider, "model": model, "error_code": "timeout", "reason": shown},
            },
        )
    if _looks_like_connectivity_error(e):
        needs_outbound = _llm_health_check_needs_outbound(provider or "", configuration)
        # With no egress at all, re-typing the endpoint won't help, so say that instead.
        if needs_outbound and not await _probe_outbound_connectivity():
            return _outbound_connectivity_error_response(provider or "", model)
        provider_name = _provider_display_name(provider)
        # Which step of connecting failed decides what the admin should go and change.
        if lookup_unfinished:
            detail = _LOOKUP_UNFINISHED_DETAIL
        elif _name_resolution_failed(e):
            detail = (
                "The hostname in these settings did not resolve, so no connection was attempted. "
                "Check its spelling, and that the name resolves where PipesHub runs."
            )
        elif never_connected:
            detail = (
                "The connection attempt got no reply at all, which points to a blocked or wrong address rather than "
                "a slow model. A firewall is the usual cause: on a Docker host, the host firewall often drops traffic "
                "from Docker's bridge network, so allow Docker's address range to reach the model's port."
            )
        else:
            detail = (
                "The address was found, but no connection could be made on that port. "
                "Check that the server is running and that PipesHub can connect to it."
            )
            if not needs_outbound:
                # The two usual causes for a model on the same machine as a containerised PipesHub.
                detail += (
                    " From a container, localhost is the container itself, and a model server that listens only on "
                    "127.0.0.1 turns containers away: point the endpoint at the host (host.docker.internal) and have "
                    "the server listen beyond 127.0.0.1."
                )
        return _config_error(
            _with_provider_reason(
                f"Couldn't reach {provider_name} at the endpoint in these settings. {detail}",
                provider, reason,
            ),
            model_config, model, error_code="endpoint_unreachable", reason=shown,
        )
    if code == "quota_exceeded":
        # OpenAI answers 429 for an empty balance as well as a rate limit; waiting only fixes the second.
        return _config_error(
            _with_provider_reason(
                f"Your {_provider_display_name(provider)} account for {name} is out of credit, so the test "
                "call was turned down. The API key is fine: add credit or raise the usage limit in the "
                "provider's billing settings, then try again.",
                provider, reason,
            ),
            model_config, model, error_code=code, reason=shown,
        )
    if code == "budget_exceeded":
        # A gateway or provider refusing for budget: the key, model name and endpoint all worked, so none of them is to blame.
        return _config_error(
            _with_provider_reason(
                f"{_provider_display_name(provider)} refused the test call for {name} because its usage limit "
                "or budget has been reached. The API key, model name and endpoint are fine: raise the limit "
                "with whoever manages the gateway or the provider account, or try again later.",
                provider, reason,
            ),
            model_config, model, error_code=code, reason=shown,
        )
    if code == "rate_limit":
        return _config_error(
            _with_provider_reason(
                f"{_provider_display_name(provider)} turned down the test call for {name} because of a "
                "rate limit or an exhausted quota. Check the account's usage limits and billing, "
                "or wait a minute, then try again.",
                provider, reason,
            ),
            model_config, model, error_code=code, reason=shown,
        )
    if code == "server_error":
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "message": _with_provider_reason(
                    f"{_provider_display_name(provider)} had a problem answering the test call for {name}. "
                    "This is usually temporary: try again in a few minutes.",
                    provider, reason,
                ),
                "details": {"provider": provider, "model": model, "error_code": "provider_error", "reason": shown},
            },
        )
    upstream = provider_response_status(e)
    if upstream is not None and 400 <= upstream < 500:
        # The server answered and refused the call (a 402, 409, 422 ...): that is its refusal to report, not our fault.
        refused = f"{_provider_display_name(provider)} refused the test call for {name} (HTTP {upstream})."
        if reason:
            message = _with_provider_reason(
                f"{refused} Change what it names, or ask whoever manages the account or gateway.", provider, reason,
            )
        else:
            message = f"{refused} Ask whoever manages the account or gateway; its own words are in the PipesHub logs."
        return _config_error(
            message,
            model_config, model, error_code="provider_refused", reason=shown,
        )
    return JSONResponse(
        status_code=500,
        content={
            "status": "error",
            "message": _with_provider_reason(_model_setup_failed_message(kind, provider), provider, reason),
            "details": {"provider": provider, "model": model, "error_code": "model_check_failed", "reason": shown},
        },
    )


def _unstamped(model_config: dict) -> dict:
    """A request body is never trusted to carry server-side annotations (underscore keys)."""
    return {k: v for k, v in model_config.items() if not k.startswith("_")}


def _cloud_identity_problem(e: BaseException) -> CloudIdentityError | None:
    seen: set[int] = set()
    current: BaseException | None = e
    while current is not None and id(current) not in seen:
        if isinstance(current, CloudIdentityError):
            return current
        seen.add(id(current))
        current = current.__cause__
    return None


def _identity_unavailable(e: BaseException) -> CloudIdentityUnavailableError | None:
    seen: set[int] = set()
    current: BaseException | None = e
    while current is not None and id(current) not in seen:
        if isinstance(current, CloudIdentityUnavailableError):
            return current
        # google-auth says this once its retries of a busy or silent metadata server are used up.
        if isinstance(current, TransportError) and "Compute Engine Metadata server unavailable" in str(current):
            return CloudIdentityUnavailableError(GOOGLE_METADATA_BUSY, HTTPStatus.SERVICE_UNAVAILABLE)
        seen.add(id(current))
        current = current.__cause__
    return None


def _identity_without_a_token(e: BaseException, provider: str | None, configuration: dict) -> CloudIdentityError | None:
    """A Google server with no service account attached finds credentials and then gets no token for them. Read so only
    for a keyless model: the same error from a service account key means the key was refused."""
    if provider != LLMProvider.VERTEX_AI.value or configuration.get("authMethod") != APPLICATION_DEFAULT_AUTH:
        return None
    if _identity_unavailable(e) is not None:
        return None
    seen: set[int] = set()
    current: BaseException | None = e
    while current is not None and id(current) not in seen:
        if isinstance(current, RefreshError) and not current.retryable:
            return CloudIdentityError(NO_GOOGLE_IDENTITY)
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _is_settings_failure(e: BaseException, model_config: dict | None = None) -> bool:
    """Whether the settings are incomplete or invalid, or the provider refused them, has no credit left for them, or
    could not be reached at all. ``model_config`` is the model being checked, which says how it signs in."""
    config = model_config or {}
    configuration = config.get("configuration")
    if isinstance(configuration, dict) and _identity_without_a_token(e, config.get("provider"), configuration):
        return True
    if isinstance(e, (CredentialsRequiredError, ModelSettingsError)) or _cloud_identity_problem(e) is not None:
        return True
    code = provider_error_code(e)
    return code in _REJECTED_SETTINGS_CODES or code in ("quota_exceeded", "budget_exceeded") or _looks_like_connectivity_error(e)


def _is_upstream_failure(e: BaseException, model_config: dict | None = None) -> bool:
    """Whether a model check failed because of what the provider or the network answered (a settings refusal, a timeout, an
    unreachable endpoint, any HTTP answer) rather than a fault of ours: those get the same reason and status as the chat check."""
    return (
        _is_settings_failure(e, model_config) or _identity_unavailable(e) is not None or _timed_out(e)
        or provider_response_status(e) is not None
    )


def _chosen_embedding_config(embedding_configs: list[dict]) -> dict:
    """The config `initialize_embedding_model` builds: the default one, else the first."""
    return next((c for c in embedding_configs if c.get("isDefault", False)), None) or (
        embedding_configs[0] if embedding_configs else {}
    )


# HTTP statuses that mean "ask again later", never "this model cannot do it".
_TRANSIENT_STATUSES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})

# Substrings providers emit when a request asked for something the model or
# deployment genuinely does not support. Matched case-insensitively; the SDKs
# involved share no exception hierarchy, so this is the only portable signal.
_CAPABILITY_ERROR_MARKERS = (
    "does not support",
    "doesn't support",
    "not supported",
    "unsupported",
    "invalid content type",
    "only allowed for messages with role",
    "image input",
    "vision",
    "multimodal",
    "unrecognized request argument",
    "unknown parameter",
)

_IMAGE_EMBEDDING_SETUP_FAILED = (
    "PipesHub couldn't set up image embedding for this provider. Check its endpoint "
    "and API key in Workspace → AI Models, then try again."
)

_IMAGE_EMBEDDING_RETURNED_NOTHING = (
    "The model returned no embedding for a test image, so images wouldn't be "
    "indexed. Check its API key and endpoint and that it accepts images, then try again."
)


class _ImageEmbeddingSettingsError(Exception):
    """Image embedding failed because of the model's settings (endpoint, API
    key), not because the model cannot embed images.

    Kept apart from a capability failure: telling the admin to uncheck
    Multimodal would switch off a capability over a wrong endpoint or key.
    `message` is fixed text; the provider's own error goes to the log only.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _is_capability_error(exc: Exception) -> bool:
    """Whether `exc` says the model cannot do the thing, as opposed to the
    request having failed for a reason that says nothing about the model.

    A rate limit, a gateway 5xx, a timeout or a bad key must never be reported
    as "this model has no vision support" -- that verdict tells an admin to
    turn off a capability their model actually has.
    """
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    if isinstance(status, int):
        if status in _TRANSIENT_STATUSES or status in (401, 403):
            return False
        if status == 400:
            return True
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return False
    message = str(exc).lower()
    return any(marker in message for marker in _CAPABILITY_ERROR_MARKERS)


async def _endpoint_refusal(config: dict) -> JSONResponse | None:
    """A 400 for a config whose endpoint this deployment may not call, else None."""
    configuration = config.get("configuration")
    if not isinstance(configuration, dict):
        return None  # the health check that follows reports the malformed config
    try:
        for field in ("endpoint", "baseUrl", "endpoint_url"):
            await require_public_endpoint(configuration.get(field))
    except ValueError as e:
        return _config_error(str(e), config, configuration.get("model", ""))
    return None


def _endpoint_path_refusal(config: dict) -> JSONResponse | None:
    """A 400 for an OpenAI-protocol endpoint that ends in an API operation path, else None."""
    configuration = config.get("configuration")
    if not isinstance(configuration, dict):
        return None
    problem = endpoint_path_problem(config.get("provider"), configuration.get("endpoint"))
    if problem is None:
        return None
    return _config_error(
        problem, config, configuration.get("model", ""), error_code="invalid_endpoint_path",
    )


async def _settings_refusal(model_type: str, config: dict) -> JSONResponse | None:
    """A 400 for settings that need no provider call to reject, else None."""
    return (
        _unknown_provider_refusal(model_type, config)
        or await _private_mode_refusal(model_type, config)
        or _endpoint_path_refusal(config)
        or await _endpoint_refusal(config)
        or _missing_credential_refusal(model_type, config)
        or _missing_field_refusal(model_type, config)
    )


async def _private_mode_refusal(model_type: str, config: dict) -> JSONResponse | None:
    """A 400 when the org runs a Private AI mode and the model is not local: its check would send a probe out."""
    from app.ai_mode.funnel import require_local_in_private_mode
    from app.ai_mode.runtime import process_config_service
    from app.exceptions.indexing_exceptions import AISettingsUnavailableError
    from app.utils.llm import (
        LLMNotConfiguredError,
        LLMUnavailableError,
        ModelNotAllowedError,
    )

    config_service = process_config_service()
    if config_service is None or not isinstance(config, dict):
        return None
    try:
        await require_local_in_private_mode(
            config_service, model_type, str(config.get("provider") or ""), config, what="model"
        )
    except ModelNotAllowedError as refused:
        # The configuration-error shape: Node shows ``message``, and reads a 400 marked "not healthy" as an
        # embedding change refused for the vectors already stored.
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "message": _settings_wording(refused),
                "error": _settings_wording(refused),
                "code": "AI_MODE_MODEL_NOT_LOCAL",
                # Where Node reads a check's machine code (`details.error_code`), relayed as `error.reasonCode`.
                "details": {"error_code": "AI_MODE_MODEL_NOT_LOCAL"},
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )
    except (LLMUnavailableError, LLMNotConfiguredError, AISettingsUnavailableError):
        # A string ``detail`` is how Node tells a 503 sent before any check ran (``unavailableBeforeCheck``) from a
        # check's own answer, so the outage is relayed as one and never as a refused setting.
        return JSONResponse(
            status_code=503,
            content={
                "detail": "This workspace's AI mode could not be read just now, so nothing was sent to the model. "
                "Try again.",
                "code": "AI_MODE_UNREADABLE",
            },
        )
    return None


def _settings_wording(refused: Exception) -> str:
    """The refusal as the admin saving the model reads it: about this setting, never about a file or a chat."""
    reason = getattr(refused, "reason", "")
    if not reason:
        return str(refused)
    return (
        f"This model can't be used here, because {reason}. If it runs on this network, mark it local; "
        "otherwise choose a model that does."
    )


async def _probe_local_endpoint(config: dict, logger: Logger) -> None:
    """After a healthy check of a local chat model: read what its server can serve (``app/ai_mode/probe.py``).
    Best effort: the health check's answer does not depend on it."""
    from app.ai_mode.probe import PROBE_TIMEOUT_S, probe_and_store
    from app.ai_mode.runtime import process_config_service
    from app.utils.error_class import log_failure

    config_service = process_config_service()
    if config_service is None:
        return
    try:
        await asyncio.wait_for(probe_and_store(config_service, config), PROBE_TIMEOUT_S * 3)
    except Exception as exc:
        log_failure(logger, "ai_mode.endpoint_probe_failed", exc, include_error_text=False)


def _filled_in_when_blank(provider: str, name: str) -> bool:
    """A field required in the form that the client builder fills in when it is blank: Fireworks' embedding
    endpoint from its stock URL, and Bedrock's region from this server's AWS setup when that names one."""
    if (provider, name) == ("fireworks", "endpoint"):
        return True
    if (provider, name) == ("bedrock", "region"):
        from app.utils.aimodels import bedrock_region

        return bedrock_region({}) is not None
    return False


_PROVIDER_KIND = {
    "llm": "chat model",
    "embedding": "embedding",
    "imageGeneration": "image generation",
    "tts": "text-to-speech",
    "stt": "speech-to-text",
    "decision": "decision model",
}


def _unknown_provider_refusal(model_type: str, config: dict) -> JSONResponse | None:
    """A 400 for a provider this server has no models for, else None. The model builders raise on one, which
    used to come back as a 500 that blamed the connection. The name is not repeated back."""
    from app.config.ai_models.providers import ai_model_registry

    if not isinstance(config, dict):
        return None
    provider = config.get("provider")
    if isinstance(provider, str) and ai_model_registry.get_provider(provider) is not None:
        return None
    configuration = config.get("configuration")
    model = configuration.get("model", "") if isinstance(configuration, dict) else ""
    kind = _PROVIDER_KIND.get(model_type, "model")
    return _config_error(
        f"PipesHub doesn't support this {kind} provider. Choose another provider, then try again.",
        {**config, "provider": None}, model, error_code="invalid_settings",
    )


def _is_asked_for(field: dict, fields: list[dict], configuration: dict) -> bool:
    """Whether this configuration asks for the field: a ``showWhen`` field only while the choice it names holds."""
    condition = field.get("showWhen")
    if not condition:
        return True
    chooser = next((other for other in fields if other["name"] == condition["field"]), {})
    return (configuration.get(condition["field"]) or chooser.get("defaultValue")) == condition["equals"]


def _missing_field_refusal(model_type: str, config: dict) -> JSONResponse | None:
    """A 400 for a config whose required setting (an endpoint, a deployment name) is empty, else None.

    The client builders read these with ``configuration["endpoint"]``, so an empty one used to come
    back as a 500 carrying a bare ``KeyError: 'endpoint'``. A field with a default is left to it.
    """
    from app.config.ai_models.providers import ai_model_registry
    from app.config.ai_models.types import MODEL_TYPE_TO_CAPABILITY

    configuration = config.get("configuration")
    provider = config.get("provider") or ""
    meta = ai_model_registry.get_provider(provider)
    if not isinstance(configuration, dict) or meta is None:
        return None
    fields = meta.get("fields", {}).get(MODEL_TYPE_TO_CAPABILITY.get(model_type, ""), [])
    for field in fields:
        name = field["name"]
        if (
            not field.get("required")
            or not _is_asked_for(field, fields, configuration)
            or field.get("isSecret")
            or field.get("fieldType") not in ("URL", "TEXT")
            or field.get("defaultValue") not in (None, "")
            or name in ("model", "modelFriendlyName")
            or _filled_in_when_blank(provider, name)
        ):
            continue
        value = configuration.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            label = field.get("displayName") or name
            article = "an" if label[:1].lower() in "aeiou" else "a"
            return _config_error(
                f"{meta.get('name') or provider} models need {article} {label}. "
                "Enter it in Workspace > AI Models, then try again.",
                config, configuration.get("model", ""), error_code="missing_required_field", field=name,
            )
    return None


def _missing_credential_refusal(model_type: str, config: dict) -> JSONResponse | None:
    """A 400 for a config whose required credential is empty, else None.

    The provider SDKs fail on a blank key before any request ("Missing
    credentials"), with an error that reads as PipesHub's fault. A field
    cleared while editing a model reaches here as "".
    """
    from app.config.ai_models.providers import ai_model_registry
    from app.config.ai_models.types import MODEL_TYPE_TO_CAPABILITY

    configuration = config.get("configuration")
    meta = ai_model_registry.get_provider(config.get("provider") or "")
    if not isinstance(configuration, dict) or meta is None:
        return None
    fields = meta.get("fields", {}).get(MODEL_TYPE_TO_CAPABILITY.get(model_type, ""), [])
    for field in fields:
        if not (field.get("required") and field.get("isSecret") and _is_asked_for(field, fields, configuration)):
            continue
        value = configuration.get(field["name"])
        if value is None or (isinstance(value, str) and not value.strip()):
            return _config_error(
                f"The {field.get('displayName') or field['name']} for {meta.get('name') or config.get('provider')} "
                "is empty. Enter it in Workspace > AI Models, then try again.",
                config, configuration.get("model", ""), error_code="missing_credentials",
            )
    return None


def _config_error(
    message: str, config: dict, model_name: str, **extra: object
) -> JSONResponse:
    """A rejected *configuration* -- the admin has to change something.

    400 rather than 500 so the caller can tell "you typed the wrong model
    name" apart from "the service broke"; `cm_controller.ts` surfaces this
    message verbatim in the model dialog.
    """
    return JSONResponse(
        status_code=400,
        content={
            "status": "error",
            "message": message,
            "details": {
                "provider": config.get("provider"),
                "model": model_name,
                **extra,
            },
        },
    )


# Set in a failed check's details when the endpoint answered a bare 404 and lacks /v1; ``_with_v1_endpoint`` removes it.
_V1_ENDPOINT = "v1_endpoint"
# What each model type's check requests under an OpenAI-compatible base URL, to name the URL that was called.
# Image, speech and transcription models are checked by listing the server's models, never by generating.
_OPERATION_PATHS = {
    "llm": "/chat/completions",
    "decision": "/chat/completions",
    "embedding": "/embeddings",
    "imageGeneration": "/models",
    "tts": "/models",
    "stt": "/models",
}


def _json_body(response: object) -> dict[str, Any]:
    try:
        content = json.loads(getattr(response, "body", b""))
    except (TypeError, ValueError):
        return {}
    return content if isinstance(content, dict) else {}


async def _with_v1_endpoint(
    model_type: str,
    model_config: dict,
    response: JSONResponse,
    recheck: Callable[[dict], Awaitable[JSONResponse]] | None,
    *,
    save_corrected: bool = False,
) -> JSONResponse:
    """A check that failed because the endpoint lacks /v1, checked again with it added.

    It passes with ``endpoint`` set to the corrected URL only when the caller saves that URL (``save_corrected``):
    otherwise the saved model would keep the URL that fails. Else the admin is told the URL that was called."""
    content = _json_body(response)
    details = content.get("details")
    v1 = details.pop(_V1_ENDPOINT, None) if isinstance(details, dict) else None
    if not v1:
        return response
    configuration = model_config.get("configuration") or {}
    retried = None
    if recheck is not None:
        retried = await recheck({**model_config, "configuration": {**configuration, "endpoint": v1}})
        if retried.status_code == 200 and save_corrected:
            return JSONResponse(status_code=200, content={**_json_body(retried), "endpoint": v1})
    path = _OPERATION_PATHS.get(model_type, "")
    called = f"{str(configuration.get('endpoint')).strip().rstrip('/')}{path}"
    provider = _provider_display_name(model_config.get("provider"))
    model = details.get("model") or ""
    if retried is None:
        message = (
            f"{provider} answered \"Not Found\" at {called}. Most OpenAI-compatible servers serve their API "
            f"under /v1: if this one does, change the endpoint to {v1}. Otherwise check the model name "
            f"\"{model}\", then try again."
        )
    elif retried.status_code == 200:
        details["error_code"] = "endpoint_missing_v1"
        message = (
            f"{called} answered \"Not Found\", but the same server answers at {v1}: the endpoint is missing /v1. "
            f"Change it to {v1} in Workspace > AI Models, then try again."
        )
    elif (
        (_json_body(retried).get("details") or {}).get("error_code") == "model_not_found"
        # A model list that answered but lacks the model is the /v1 route's own answer, kept below.
        and (_json_body(retried).get("details") or {}).get("listed") is not False
    ):
        message = (
            f"{provider} answered \"Not Found\" at {called}, and at {v1}{path} too. Check that the endpoint is the "
            f"server's OpenAI API base URL and that \"{model}\" is a model it serves, then try again."
        )
    else:
        # The /v1 route exists, so its answer is the one that says what is wrong: keep its status and details.
        content = _json_body(retried)
        message = (
            f"{called} answered \"Not Found\". With /v1 added ({v1}), it answered: "
            f"{content.get('message') or 'an error'}"
        )
        response = retried
    content["message"] = message
    return JSONResponse(status_code=response.status_code, content=content)


def _response_text(response: object) -> str:
    """Readable text from a LangChain response, for a user-facing message.

    Interpolating the response object itself puts `additional_kwargs={...}
    usage_metadata={...}` in front of an admin.
    """
    content = getattr(response, "content", response)
    if isinstance(content, list):
        content = " ".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    text = str(content or "").strip()
    return text[:300]


async def _invoke_with_timeout(
    model: BaseChatModel, payload: str | list[BaseMessage], timeout: float,
) -> BaseMessage:
    """Call a chat model, preferring its async path.

    `asyncio.wait_for(asyncio.to_thread(...))` abandons the *await* on timeout
    while the worker thread keeps running until the provider's own timeout
    (360 s by default) -- a leaked thread per timed-out health check. The async
    client cancels for real.
    """
    if inspect.iscoroutinefunction(getattr(model, "ainvoke", None)):
        return await asyncio.wait_for(model.ainvoke(payload), timeout=timeout)
    return await asyncio.wait_for(asyncio.to_thread(model.invoke, payload), timeout=timeout)


async def _embed_with_timeout(
    model: Embeddings, texts: list[str], timeout: float,
) -> list[list[float]]:
    """Embed documents, preferring the async path -- see `_invoke_with_timeout`."""
    # `hasattr` is not enough: a wrapper can expose a non-async `aembed_documents`,
    # and awaiting its return value fails at runtime.
    if inspect.iscoroutinefunction(getattr(model, "aembed_documents", None)):
        return await asyncio.wait_for(model.aembed_documents(texts), timeout=timeout)
    return await asyncio.wait_for(
        asyncio.to_thread(model.embed_documents, texts), timeout=timeout,
    )


def _load_test_image() -> str:
    """Loads the base64 encoded test image from a file."""
    file_path = os.path.join(os.path.dirname(__file__), '..', '..', 'assets', 'test_image.b64')
    with open(file_path, 'r') as f:
        return f.read().strip()

_TEST_IMAGE: str | None = None

def _get_test_image() -> str:
    global _TEST_IMAGE
    if _TEST_IMAGE is None:
        _TEST_IMAGE = _load_test_image()
    return _TEST_IMAGE


def _web_search_unhealthy(status_code: int, error: str, error_type: str | None = None) -> JSONResponse:
    content = {"status": "not healthy", "error": error, "timestamp": get_epoch_timestamp_in_ms()}
    if error_type:
        # Lets the caller tell a passing refusal (blocked, rate limited) from a real failure
        # without matching the wording of the message.
        content["errorType"] = error_type
    return JSONResponse(status_code=status_code, content=content)


_NOT_CONFIGURED_HINTS = {
    "api_key": "{name} needs an API key. Add it in the web search settings, then try again.",
    "base_url": "{name} needs the http(s) address of its server.",
    "searxng_json": "SearXNG refused to answer in JSON: add json to search.formats in its settings.yml.",
    "server_version": "{name} 0.9.4 or later is required; older versions are unsafe to expose.",
}


def _web_search_failure(provider: str, error: WebError) -> JSONResponse:
    name = provider_name(provider)
    if isinstance(error, TimedOut):
        return _web_search_unhealthy(408, f"{name} didn't answer in time. Check your network, then try again.")
    if isinstance(error, UnknownProvider):
        return _web_search_unhealthy(400, f"{name} isn't a web search provider this server knows.")
    if isinstance(error, NotConfigured):
        # Fixed wording per reason: the error's own message can quote what a remote server said.
        hint = _NOT_CONFIGURED_HINTS.get(error.reason, _NOT_CONFIGURED_HINTS["api_key"])
        return _web_search_unhealthy(400, hint.format(name=name))
    if isinstance(error, AuthFailed):
        return _web_search_unhealthy(400, f"{name} didn't accept the API key. Check the key in the web search settings, then try again.")
    if isinstance(error, RateLimited):
        return _web_search_unhealthy(
            400, f"{name} is limiting requests right now. Wait a minute, then try again.", "rate_limited",
        )
    if isinstance(error, QuotaExceeded):
        return _web_search_unhealthy(400, f"{name} says this account's search credits are used up. Check the plan, then try again.")
    if isinstance(error, Blocked):
        return _web_search_unhealthy(
            400, f"{name} blocked the test search as automated traffic. Try again later, or add a provider that uses an API key.",
            "blocked",
        )
    if isinstance(error, UpstreamError) and error.status:
        return _web_search_unhealthy(
            400, f"{name} returned an error ({error.status}). Try again in a minute; if it keeps failing, check the web search settings.",
        )
    return _web_search_unhealthy(
        500, f"Couldn't reach {name} for web search. Check its API key in the web search settings, then try again.",
    )


@router.post("/web-search-health-check")
async def web_search_health_check(request: Request, provider_config: dict = Body(...)) -> JSONResponse:
    """Health check endpoint to validate a web search or page-reading provider configuration."""
    provider = provider_config.get("provider", "duckduckgo")
    configuration = provider_config.get("configuration") or {}
    deadline = Deadline.after(_WEB_SEARCH_HEALTH_TIMEOUTS_S.get(provider, 33.0))
    try:
        await check_provider(provider, configuration, deadline)
    except WebError as e:
        request.app.container.logger().warning(f"Web search health check failed for {provider}: {e.error_type}")
        return _web_search_failure(provider, e)
    except Exception as e:
        request.app.container.logger().error(f"Web search health check failed for {provider}: {error_text(e)}")
        return _web_search_failure(provider, WebError(str(e)))
    return JSONResponse(
        status_code=200,
        content={
            "status": "healthy",
            "message": f"Web search provider '{provider}' is responding",
            "timestamp": get_epoch_timestamp_in_ms(),
        },
    )


@router.post("/model-endpoint-check")
async def model_endpoint_check(model_configs: list[dict] = Body(...)) -> JSONResponse:
    """Whether this deployment may call each config's endpoint, without calling the model.
    For model types saved without a health check of their own."""
    for model_config in model_configs:
        refusal = await _endpoint_refusal(model_config)
        if refusal is not None:
            return refusal
    return JSONResponse(
        status_code=200,
        content={"status": "healthy", "timestamp": get_epoch_timestamp_in_ms()},
    )


@router.post("/llm-health-check")
async def llm_health_check(request: Request, llm_configs: list[dict] = Body(...)) -> JSONResponse:
    """Validate a batch of LLM configurations (used by the bulk config write).

    Delegates to `perform_llm_health_check`, the same implementation the
    per-model route uses. These two used to be separate code paths that
    checked different things -- this one resolved a model through `get_llm`
    and sent one prompt, while the per-model route probed vision and
    capabilities -- so which checks ran depended on which screen the admin
    happened to use.
    """
    logger = request.app.container.logger()
    if not llm_configs:
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "message": "No LLM configurations provided",
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )

    for llm_config in llm_configs:
        response = await _settings_refusal("llm", llm_config) or await perform_llm_health_check(llm_config, logger)
        if response.status_code != 200:
            # Nothing here saves a corrected endpoint, so a check that passes with /v1 still fails, naming the URL.
            return await _with_v1_endpoint(
                "llm", llm_config, response, lambda config: perform_llm_health_check(config, logger),
            )
        await _probe_local_endpoint(llm_config, logger)

    return JSONResponse(
        status_code=200,
        content={
            "status": "healthy",
            "message": f"All {len(llm_configs)} LLM configuration(s) are responding",
            "timestamp": get_epoch_timestamp_in_ms(),
        },
    )

async def initialize_embedding_model(request: Request, embedding_configs: list[dict]) -> tuple[Any, Any, Any]:
    """Initialize the embedding model and return necessary components."""
    app = request.app
    logger = app.container.logger()

    logger.info("Starting embedding health check", extra={"count": len(embedding_configs)})

    retrieval_service = await app.container.retrieval_service()
    logger.info("Retrieved retrieval service")

    try:
        if not embedding_configs:
            logger.info("Using default embedding model")
            dense_embeddings = await asyncio.to_thread(get_default_embedding_model)
        else:
            dense_embeddings = None
            for config in embedding_configs:
                if config.get("isDefault", False):
                    dense_embeddings = await asyncio.to_thread(get_embedding_model, config["provider"], _unstamped(config))
                    break

            if not dense_embeddings:
                for config in embedding_configs:
                    dense_embeddings = await asyncio.to_thread(get_embedding_model, config["provider"], _unstamped(config))
                    break

            if not dense_embeddings:
                raise ModelSettingsError(_EMBEDDING_SETTINGS_INVALID)
    except Exception as e:
        logger.error(f"Failed to initialize embedding model: {error_text(e)}", exc_info=True)
        if _is_settings_failure(e, _chosen_embedding_config(embedding_configs)) or _identity_unavailable(e):
            raise
        raise HTTPException(
            status_code=500,
            detail={
                "status": "not healthy",
                "error": EMBEDDING_UNAVAILABLE_MESSAGE,
                "timestamp": get_epoch_timestamp_in_ms(),
            }
        ) from e

    if dense_embeddings is None:
        raise HTTPException(
            status_code=500,
            detail={
                "status": "not healthy",
                "error": EMBEDDING_UNAVAILABLE_MESSAGE,
                "details": {
                    "embedding_model": "initialization_failed",
                    "vector_store": "unknown",
                    "llm": "unknown"
                }
            }
        )

    return dense_embeddings, retrieval_service, logger

async def verify_embedding_health(dense_embeddings, logger) -> int:
    """Verify embedding model health by generating a test embedding."""
    sample_embedding = await dense_embeddings.aembed_query("Test message to verify embedding model health.")
    embedding_size = len(sample_embedding)

    if not sample_embedding or embedding_size == 0:
        logger.error("Embedding model returned empty embedding")
        raise HTTPException(
            status_code=500,
            detail={
                "status": "not healthy",
                "error": "Embedding model returned empty embedding",
                "timestamp": get_epoch_timestamp_in_ms(),
            }
        )

    return embedding_size

_identity_of = embedding_identity


async def _current_identity(retrieval_service: Any) -> str | None:  # noqa: ANN401
    try:
        ai_models = await retrieval_service.config_service.get_config(config_node_constants.AI_MODELS.value, use_cache=False)
        configs = (ai_models or {}).get("embedding") or []
        chosen = next((c for c in configs if c.get("isDefault", False)), configs[0] if configs else None)
        return _identity_of(chosen)
    except Exception:
        return None


EMBEDDING_CHANGE_UNSUPPORTED_CODE = "embedding_change_unsupported"      # the API gateway shows this refusal's own text


def _spaces_per_org(retrieval_service: Any) -> bool:  # noqa: ANN401
    caps = retrieval_service.vector_db_service.get_capabilities()
    return getattr(caps, "spaces_per_org", False) is True


async def handle_model_change(
    retrieval_service,
    current_model_name: str,
    new_model_name: str,
    existing_vector_size: int,
    points_count: int,
    embedding_size: int,
    logger,
    current_identity: str | None = None,
    new_identity: str | None = None,
) -> None:
    """Handle embedding model changes and collection recreation if needed."""
    current_model_name = normalize_embedding_model_name(current_model_name)
    new_model_name = normalize_embedding_model_name(new_model_name)

    model_name_changed = (
        current_model_name is not None
        and new_model_name is not None
        and current_model_name != new_model_name
    )
    dimension_mismatch = (
        existing_vector_size != 0 and existing_vector_size != embedding_size
    )

    # With one vector space per org, what the entity store stamps on its points is the full ``provider:model`` (and the dimension
    # is compared above), so a provider switch for the "same" model is a change as well.
    identity_changed = (
        _spaces_per_org(retrieval_service)
        and current_identity is not None
        and new_identity is not None
        and current_identity != new_identity
    )

    changed = model_name_changed or dimension_mismatch or identity_changed
    # The survey sees records only and the identities come from the config: where either is unavailable, an unchanged answer proves
    # nothing about the org's space (entity points of another dimension or provider may be in it), so the space itself is asked.
    unknown = _spaces_per_org(retrieval_service) and (
        existing_vector_size == 0 or current_identity is None or new_identity is None
    )
    if not changed and not unknown:
        return

    if changed and model_name_changed:
        logger.warning(
            f"Detected embedding model change: '{current_model_name}' -> '{new_model_name}'"
        )
    if dimension_mismatch:
        logger.warning(
            f"Detected vector dimension mismatch: collection has {existing_vector_size}, "
            f"new model produces {embedding_size}"
        )

    if _spaces_per_org(retrieval_service):
        # The org's embedding space is tied to the model that first wrote to it: the org's points decide, not the records survey. Entity
        # and memory points do not count (memory's projection is dropped by the rebuild and refilled by its reconciler): they are a projection of the graph, which the entity index rebuild drops and re-embeds for the new model
        # (``EntityVectorStore.recreate_stale_collection``), and an org that has them from its creation could otherwise never pick a
        # model. While the org holds no other point the change is allowed: the space is replaced on the first write that carries the new
        # model, and the database refuses if a point exists by then. This is a read only.
        identity = f"{new_identity}:{embedding_size}" if new_identity else None
        current = f"{current_identity}:{existing_vector_size}" if current_identity and existing_vector_size else None
        try:
            holds_points = await retrieval_service.vector_db_service.org_holds_points(
                except_collection=(CollectionType.ENTITIES.value, retrieval_service.collection_registry.memory_collection_name())
            )
            # Going (back) to the model and dimension the space already takes changes nothing: an admin can always return to it.
            accepts = not holds_points or await retrieval_service.vector_db_service.org_space_accepts(
                identity, embedding_size, current
            )
        except Exception as e:  # a read that failed proves nothing: refuse (503) rather than let an unaccepted change through
            raise CollectionSurveyError(f"could not read the organisation's vector space: {type(e).__name__}") from e
        if accepts:
            if existing_vector_size != 0 or not changed:
                if changed:
                    await _reset_memory_projection(retrieval_service)
                logger.info("The org's vector space accepts the embedding: allowed")
                return
        else:
            logger.warning(
                "Rejected embedding change: the org's vector space is pinned to the previous model and there is no space flip yet."
            )
            raise HTTPException(
                status_code=400,
                detail={
                    "status": "not healthy",
                    "code": EMBEDDING_CHANGE_UNSUPPORTED_CODE,
                    "error": (
                        "The embedding model cannot be changed yet: this installation keeps "
                        "vectors in PostgreSQL (pgvector), where each organisation's vector "
                        "space is tied to the model that first indexed it, and existing "
                        "data cannot be re-embedded in place. Keep the current embedding "
                        "model, or set up a new installation to use another one."
                    ),
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )

    if points_count > 0:
        logger.warning(
            f"Rejected embedding change: the managed collection(s) contain "
            f"{points_count} point(s) indexed with the previous model."
        )
        raise HTTPException(
            status_code=400,
            detail={
                "status": "not healthy",
                "error": (
                    "Embedding model cannot be changed while the vector store "
                    "contains data indexed with a different model. Please "
                    "remove existing indexed documents first, then change the "
                    "embedding model."
                ),
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )

    if existing_vector_size == 0 and changed:
        # No records collection to rebuild, but the memory projection (it may be all the install holds) is of the outgoing model.
        await _reset_memory_projection(retrieval_service)
    if existing_vector_size != 0:
        try:
            await recreate_collection(retrieval_service, embedding_size, logger, embedding_model=new_model_name)
        except Exception as e:
            # Reporting success would let the caller save (or delete) the model.
            # The rebuild drops each collection before creating it, so the empty
            # collection may be gone; the manifest keeps it, and the write path
            # creates it again at the dimension of the model then in use.
            raise _embedding_change_refused(
                "The vector store could not be rebuilt for the new embedding "
                "model, so the model was not changed. The empty collection "
                "may already have been removed; it is created again on the "
                "next upload. Check that the vector store is reachable and "
                "try again.",
                "vector_store_rebuild_failed",
            ) from e

async def _reset_memory_projection(retrieval_service) -> None:  # noqa: ANN001
    """Remove the memory projection of the outgoing model: the org's own (a store with a space per org, where the model is the
    org's) or the whole collection (an install-wide model). Refused, like a failed rebuild, when the store cannot do it."""
    from app.modules.memory_index.index import MemoryIndex
    from app.modules.memory_index.model_change import reset_for_model_change
    from app.modules.memory_index.watermarks import ProjectionWatermarks
    from app.services.vector_db.collection_epoch import CollectionEpochs

    registry = retrieval_service.collection_registry
    org_scoped = _spaces_per_org(retrieval_service)
    try:
        org_id = org_context.current_org_id() if org_scoped else None
        index = MemoryIndex(
            retrieval_service.vector_db_service, registry,
            CollectionEpochs(retrieval_service.config_service, logging.getLogger(__name__)),
            ProjectionWatermarks(retrieval_service.config_service),
        ) if org_scoped else None
        await reset_for_model_change(index, registry, org_id, org_scoped=org_scoped)  # type: ignore[arg-type]
    except Exception as e:
        raise _embedding_change_refused(
            "The memory index could not be cleared for the new embedding model, so the model was not changed. "
            "Check that the vector store is reachable and try again.",
            "vector_store_rebuild_failed",
        ) from e


async def recreate_collection(retrieval_service, embedding_size, logger, *, embedding_model: str | None = None) -> None:
    """Rebuild every managed records collection for the new embedding dimension.

    Routed through CollectionRegistry so each rebuilt collection gets the same
    config, payload indexes, and manifest entry as one created by the normal
    indexing write path — and so a multi-collection strategy rebuilds all of
    them, not just the one this service happens to name.

    The entity index is left alone, as in ``survey_managed_collections``: the
    indexing service recreates and re-embeds it once the new model is saved.
    """
    registry = retrieval_service.collection_registry
    try:
        recreated = await registry.recreate_records_collections(embedding_size, embedding_model=embedding_model)
        if not recreated:
            # Nothing managed yet. There is no collection to rebuild, and
            # creating one here would have to invent a context — which under a
            # strategy that names collections per org or connector names a
            # collection belonging to nobody. The indexing write path pins the
            # dimension on first use, from the record that actually needs it.
            logger.info(
                "No managed collections to recreate; the indexing write path "
                "will create them at dimension %s on first use",
                embedding_size,
            )
            return
        logger.info(
            f"Successfully recreated collection(s) {recreated} with vector size {embedding_size}"
        )
    except Exception as e:
        logger.error(f"Failed to recreate collection: {error_text(e)}", exc_info=True)
        raise


class CollectionSurveyError(Exception):
    """The existing index state could not be established.

    Distinct from "there is nothing indexed", and the distinction decides
    whether an embedding-model change is allowed to drop collections. Treating
    an unreadable survey as an empty one is a fail-open on a destructive
    operation, so this propagates.
    """


async def survey_managed_collections(retrieval_service, logger) -> tuple[int, int]:
    """Aggregate (dense dimension, total points) over every managed records collection.

    The embedding-model guard must reject a change while *any* records
    collection still holds data, so the enumeration is read fresh: a cached
    view could miss a collection another service created since this process
    started, and the guard would wave the change through while that collection
    still holds vectors from the outgoing model. It is read strictly for the
    same reason: a manifest that cannot be read otherwise answers as an empty
    one, which is "nothing indexed".

    The entity index is left out: it is a projection of the graph that the
    indexing service recreates and re-embeds itself for a new model
    (``entity_index_rebuild``), not content the admin must delete first.
    """
    registry = retrieval_service.collection_registry
    try:
        managed = [
            entry
            for entry in await registry.list_managed_collections(
                fresh=True, strict=True
            )
            if entry.collection_type == CollectionType.RECORDS.value
        ]
        existing_vector_size = 0
        points_count = 0
        for entry in managed:
            info = await retrieval_service.vector_db_service.get_collection_info(
                entry.name
            )
            if not info.exists:
                continue
            if not existing_vector_size:
                existing_vector_size = info.dense_dimension or 0
            points_count += info.points_count or 0
    except Exception as e:
        raise CollectionSurveyError(
            f"Could not determine what the vector store currently holds: {e}"
        ) from e

    logger.debug(
        f"Surveyed {len(managed)} managed collection(s): "
        f"dimension={existing_vector_size}, points={points_count}"
    )
    return existing_vector_size, points_count


async def check_collection_info(
    retrieval_service,
    dense_embeddings,
    embedding_size,
    logger,
    new_config: dict | None = None,
) -> None:
    """Check and validate collection information using provider-neutral get_collection_info()."""
    if _spaces_per_org(retrieval_service):
        # The survey of such a provider is the calling org's: with no org bound it sees no space and no point, which would read as
        # "nothing indexed" and let the change through. Fail closed.
        try:
            org_context.current_org_id()
        except (org_context.MissingOrgContext, org_context.SystemContextNotAllowed):
            logger.error("Refusing to validate the embedding change: no organisation is bound to this request")
            raise _embedding_change_refused(
                "Could not tell which organisation's vector space this embedding model change affects, "
                "so it cannot be validated. Retry the request.",
                "embedding_change_org_unknown",
                with_timestamp=False,
            ) from None
    try:
        existing_vector_size, points_count = await survey_managed_collections(
            retrieval_service, logger
        )

        current_model_name = await retrieval_service.get_current_embedding_model_name()
        new_model_name = retrieval_service.get_embedding_model_name(dense_embeddings)

        logger.info(f"Current model name: {current_model_name}")
        logger.info(f"New model name: {new_model_name}")
        logger.info(f"Collection points count: {points_count}")

        await handle_model_change(
            retrieval_service,
            current_model_name,
            new_model_name,
            existing_vector_size,
            points_count,
            embedding_size,
            logger,
            current_identity=await _current_identity(retrieval_service),
            new_identity=_identity_of(new_config),
        )

    except HTTPException:
        raise
    except CollectionSurveyError as e:
        # Fail closed. Proceeding here would let an embedding-model change be
        # accepted — and collections dropped — on the strength of a survey that
        # never ran, which is unrecoverable; refusing costs a retry.
        logger.error(f"Refusing to validate the embedding change: {error_text(e)}", exc_info=True)
        raise _embedding_change_refused(
            "Could not verify what the vector store currently holds, so "
            "an embedding model change cannot be validated. Check vector "
            "store connectivity and retry.",
            "vector_store_unverified",
        ) from e
    except Exception as e:
        # Connectivity / not-found errors during startup are non-fatal: log and
        # let the health check proceed rather than blocking the service from starting.
        logger.warning(f"Unexpected error checking vector db collection: {error_text(e)}", exc_info=True)

@router.post("/embedding-health-check")
async def embedding_health_check(request: Request, embedding_configs: list[dict] = Body(...)) -> JSONResponse:
    """Health check endpoint to validate embedding configurations."""
    logger = request.app.container.logger()
    try:
        for embedding_config in embedding_configs:
            refusal = await _settings_refusal("embedding", embedding_config)
            if refusal is not None:
                return refusal

        # Initialize components
        dense_embeddings, retrieval_service, logger = await initialize_embedding_model(request, embedding_configs)

        # Verify embedding health
        embedding_size = await verify_embedding_health(dense_embeddings, logger)

        # Check collection info and handle model changes
        await check_collection_info(
            retrieval_service, dense_embeddings, embedding_size, logger,
            new_config=_chosen_embedding_config(embedding_configs),
        )

        # Initialize vector store as None
        retrieval_service.vector_store = None

        logger.info("Embedding health check completed successfully")

        return JSONResponse(
            status_code=200,
            content={
                "status": "healthy",
                "message": f"Embedding model is responding. Sample embedding size: {embedding_size}",
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )

    except HTTPException as he:
        detail = he.detail
        if isinstance(detail, dict) and "error" in detail and "message" not in detail:
            detail = {**detail, "message": detail["error"]}
        return JSONResponse(status_code=he.status_code, content=detail)
    except Exception as e:
        logger.error(f"Embedding health check failed: {error_text(e)}", exc_info=True)
        config = _chosen_embedding_config(embedding_configs)
        if _is_upstream_failure(e, config):
            model = (config.get("configuration") or {}).get("model") or ""
            return await _with_v1_endpoint(
                "embedding", config, await _model_setup_failed_response("embedding model", config, model, e), None,
            )
        error_msg = EMBEDDING_UNAVAILABLE_MESSAGE
        return JSONResponse(
            status_code=500,
            content={
                "status": "not healthy",
                "error": error_msg,
                "message": error_msg,
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )

_LLM_HEALTH_TIMEOUT_S = 120.0
# A check now makes up to three calls per model (text, image, tools) and may
# cover several models, so each call having its own ceiling does not bound the
# request. Kept under the caller's own timeout (`ai.service.command.ts`).
_LLM_HEALTH_TOTAL_TIMEOUT_S = 420.0
# A stream is expected to start promptly even when the full answer is long;
# this only waits for the first content chunk.
_STREAM_PROBE_TIMEOUT_S = 60.0

# What the platform assumes when a model's context window is not configured
# (`chatbot.py`'s DEFAULT_CONTEXT_LENGTH). Worth reporting rather than
# assuming quietly: the value sizes how much of a document one read returns
# and which prompt scaffolding the model gets (`model_tier.py`), so an unset
# window silently caps a 1M-token model at the default.
ASSUMED_CONTEXT_LENGTH = 128_000
# Outside this range the value is a typo, not a window.
MIN_PLAUSIBLE_CONTEXT_LENGTH = 1_024
MAX_PLAUSIBLE_CONTEXT_LENGTH = 20_000_000
# The tool probe repeats a prompt the model has already answered once, so it
# gets a tighter budget: a model is now checked with up to three calls (text,
# image, tools) and the caller's own ceiling has to cover all of them.
_TOOL_PROBE_TIMEOUT_S = 60.0

_TEXT_PROBE = (
    "Hello, this is a health check test. Please respond with "
    "'Health check successful' if you can read this message."
)
# The image is a solid-colour square (see `assets/test_image.b64`); asking
# about it means a model that cannot actually see the image answers wrongly
# or not at all instead of returning something generic that still "passes".
_IMAGE_PROBE = "What is in this image? Answer in a few words."


class _HealthProbe(BaseModel):
    """Trivial tool used only to check that the model accepts bound tools."""

    query: str = Field(description="Anything at all; this tool is never run.")


def _bind_probe_tool(llm_model: BaseChatModel) -> Any:  # noqa: ANN401
    return llm_model.bind_tools([
        StructuredTool.from_function(
            func=lambda query: query,
            name="health_probe",
            description="A no-op probe used by the health check.",
            args_schema=_HealthProbe,
        ),
    ])


async def _check_tool_calling(llm_model: BaseChatModel, logger: Logger) -> bool:
    """Whether this model accepts bound tools.

    Every agent turn binds tools, and `LangChainTransport._bind_tools` fails
    the turn rather than silently dropping them, so a model that cannot take
    them is unusable for agents even though it answers plain prompts. Reported
    rather than fatal: the same model may still be a fine choice for the
    indexing and image-description roles.

    A refusal that asks for the Responses API (Azure's gpt-6 models refuse
    tools on Chat Completions even with Reasoning unticked) is tried once more
    there, as an agent turn would retry it (`LangChainTransport._api_shape_fallback`).
    """
    try:
        bound = _bind_probe_tool(llm_model)
    except Exception as exc:
        logger.info("Model does not accept bound tools: %s", error_text(exc))
        return False

    try:
        await _invoke_with_timeout(bound, _TEXT_PROBE, _TOOL_PROBE_TIMEOUT_S)
    except Exception as exc:
        if is_api_shape_conflict(exc) and hasattr(llm_model, "use_responses_api") \
                and not getattr(llm_model, "use_responses_api", None):
            try:
                await _invoke_with_timeout(
                    _bind_probe_tool(responses_api_copy(llm_model)), _TEXT_PROBE, _TOOL_PROBE_TIMEOUT_S,
                )
            except Exception as retry_exc:
                exc = retry_exc
            else:
                logger.info("Model accepts tools on the Responses API, not on Chat Completions: %s", error_text(exc))
                return True
        if _is_capability_error(exc):
            logger.info("Model rejected a request carrying tools: %s", error_text(exc))
            return False
        # A rate limit or a gateway blip says nothing about tool support;
        # the plain-text probe already proved the model answers.
        logger.warning("Tool-calling probe inconclusive, assuming supported: %s", error_text(exc))
    return True


def _configuration_warnings(llm_config: dict, model_names: list[str]) -> list[str]:
    """Settings that are wrong, or missing, but no longer fatal.

    An unset context length is the quiet one: the platform falls back to a
    default that decides how much of a document one read returns, so a 1M-token
    model configured without a window behaves like a 128k one.

    A Bedrock model id names its own provider, so a contradicting dropdown is
    corrected at request time rather than sent to Bedrock (which rejects it
    with "extraneous key [thinking] is not permitted" -- an error naming
    neither the setting at fault nor the model it was set on). The check still
    reports it: silently fixing a wrong setting leaves it wrong, and the next
    person to read the config sees a provider that is not what runs.

    Bedrock nests its providers -- the outer one is "bedrock", and
    `configuration.provider` names the foundation model's own vendor.
    """
    from app.utils.aimodels import bedrock_provider_mismatch

    warnings: list[str] = []
    if _configured_context_length(llm_config) is None:
        warnings.append(
            f"Note: this model's context length is not set, so "
            f"{ASSUMED_CONTEXT_LENGTH:,} tokens is assumed. That value decides how much "
            f"of a document a single read returns — set it to the model's real window."
        )

    if _normalize_provider_key(llm_config.get("provider")) != "bedrock":
        return warnings

    configured = (llm_config.get("configuration") or {}).get("provider")
    for model_name in model_names:
        identified = bedrock_provider_mismatch(configured, model_name)
        if identified:
            warnings.append(
                f"Note: this model's provider is set to '{configured}', but the model id "
                f"identifies it as '{identified}'. It was used as '{identified}' for this "
                f"check — update the provider on this model."
            )
    return warnings


def _normalize_provider_key(provider: str | None) -> str:
    return (provider or "").strip().lower().replace("-", "").replace("_", "")


async def _check_streaming(llm_model: BaseChatModel, logger: Logger) -> bool:
    """Whether this model streams.

    Every answer reaches the user through `astream`, so a model that only
    supports a blocking call still works but delivers the whole reply at once
    after a long silence. Reported rather than fatal: the indexing and
    image-description roles never stream.
    """
    if not hasattr(llm_model, "astream"):
        return False
    try:
        async with asyncio.timeout(_STREAM_PROBE_TIMEOUT_S):
            async for chunk in llm_model.astream(_TEXT_PROBE):
                if getattr(chunk, "content", None):
                    return True
        return False
    except Exception as exc:
        if _is_capability_error(exc):
            logger.info("Model does not support streaming: %s", error_text(exc))
            return False
        # A rate limit or a gateway blip says nothing about streaming, and the
        # plain probe already proved the model answers.
        logger.warning("Streaming probe inconclusive, assuming supported: %s", error_text(exc))
        return True


def _configured_context_length(llm_config: dict) -> int | None:
    """The window an admin set, in either shape the config manager sends."""
    for source in (llm_config, llm_config.get("configuration") or {}):
        raw = source.get("contextLength")
        if raw in (None, ""):
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            return -1        # present and unusable: reported, never ignored
    return None


def _effective_context_length(llm_config: dict) -> int:
    configured = _configured_context_length(llm_config)
    return configured if configured and configured > 0 else ASSUMED_CONTEXT_LENGTH


def _validate_context_length(llm_config: dict, model_string: str) -> JSONResponse | None:
    """Reject a window that cannot be one, before spending a provider call."""
    configured = _configured_context_length(llm_config)
    if configured is None:
        return None
    if not (MIN_PLAUSIBLE_CONTEXT_LENGTH <= configured <= MAX_PLAUSIBLE_CONTEXT_LENGTH):
        return _config_error(
            f"Context length {configured} is not a usable window. Set it to the model's "
            f"context window in tokens (between {MIN_PLAUSIBLE_CONTEXT_LENGTH:,} and "
            f"{MAX_PLAUSIBLE_CONTEXT_LENGTH:,}), or leave it empty to assume "
            f"{ASSUMED_CONTEXT_LENGTH:,}.",
            llm_config, model_string,
        )
    return None


def _validate_default_reasoning_effort(llm_config: dict, model_string: str) -> JSONResponse | None:
    """Reject an effort the LLM factory would refuse, before spending a provider call."""
    try:
        model_default_reasoning_effort(llm_config)
        model_custom_reasoning_effort(llm_config)
    except ValueError as e:
        return _config_error(str(e), llm_config, model_string)
    return None


def _custom_effort_refused(e: Exception, llm_config: dict, model_name: str) -> JSONResponse | None:
    accepted = accepted_efforts(_provider_answer(e))
    if accepted is None:
        return None
    message = (
        f'{_provider_display_name(llm_config.get("provider"))} refused the custom reasoning effort '
        f'"{model_custom_reasoning_effort(llm_config)}" for {model_name}.'
    )
    accepted = [effort for effort in accepted if effort.lower() != "none"]
    message += f" It says it takes: {', '.join(accepted)}." if accepted else " Try another value, or choose a level."
    return _config_error(message, llm_config, model_name, error_code="invalid_settings")


async def perform_llm_health_check(
    llm_config: dict,
    logger: Logger,
) -> JSONResponse:
    """Verify an LLM configuration against the real provider.

    Checks, in order: the model answers at all; if flagged multimodal, that it
    can actually read an image; and whether it accepts bound tools, which every
    agent turn requires.
    """
    provider = llm_config.get("provider", "") or ""
    configuration = llm_config.get("configuration") or {}
    if not isinstance(configuration, dict):
        configuration = {}
    model_string = configuration.get("model") or ""
    # Bound before anything can fail so the error handlers below always have
    # something to report.
    model_name = ""
    friendly_name = llm_config.get("modelFriendlyName", "")
    check_effort = False

    try:
        logger.info("Performing LLM health check for %s with model %s", provider, model_string)
        model_names = iter_model_names(configuration)
        if not model_names:
            logger.error("No valid model names in configuration for %s", provider)
            return _config_error(
                "No valid model names found in configuration", llm_config, model_string,
            )

        context_error = _validate_context_length(llm_config, model_string)
        if context_error is not None:
            return context_error
        effort_error = _validate_default_reasoning_effort(llm_config, model_string)
        if effort_error is not None:
            return effort_error

        # Node registers every name in the list as its own model
        # (`cm_controller.ts`'s model flattening), so every name is checked.
        results: list[dict[str, Any]] = []
        # Set by a save of the model's settings. Not by rotating a key: a setting the admin is not editing must not block it.
        check_effort = bool(llm_config.get("checkReasoningEffort")) and bool(model_custom_reasoning_effort(llm_config))
        async with asyncio.timeout(_LLM_HEALTH_TOTAL_TIMEOUT_S):
            for model_name in model_names:
                problem = custom_effort_problem(provider, llm_config, model_name) if check_effort else None
                if problem is not None:
                    return _config_error(problem, llm_config, model_name)
                with without_substitutes() if check_effort else nullcontext():
                    result = await _check_one_llm(llm_config, model_name, logger)
                if isinstance(result, JSONResponse):
                    return result
                results.append(result)

        tool_calling = all(r["tool_calling"] for r in results)
        streaming = all(r["streaming"] for r in results)
        message = f"LLM model is responding. Sample response: {results[0]['sample']}"
        for warning in _configuration_warnings(llm_config, model_names):
            message += f" {warning}"
        if not tool_calling:
            message += (
                " Note: this model did not accept bound tools, so it cannot be "
                "used for agents. It can still be used for indexing."
            )
        if not streaming:
            message += (
                " Note: this model did not stream a response. Answers are streamed to "
                "the user, so replies from this model may arrive only when complete."
            )
        return JSONResponse(
            status_code=200,
            content={
                "status": "healthy",
                "message": message,
                "capabilities": {
                    "tool_calling": tool_calling,
                    "streaming": streaming,
                    "multimodal": bool(
                        llm_config.get("isMultimodal", False)
                        or configuration.get("isMultimodal", False)
                    ),
                    # What the platform will actually use: the configured
                    # window, or the assumption standing in for it.
                    "context_length": _effective_context_length(llm_config),
                },
                "models": [r["model"] for r in results],
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )

    except asyncio.TimeoutError:
        logger.error(
            "LLM health check timed out for %s model %s (%s)", provider, model_string, friendly_name,
        )
        return JSONResponse(
            status_code=504,
            content={
                "status": "error",
                "message": (
                    "LLM health check timed out. For cloud providers, verify your API key "
                    "and that PipesHub containers can reach the internet. "
                    "See deployment/docker-compose/ADVANCED_DEPLOYMENT.md#container-outbound-connectivity."
                ),
                "details": {
                    "error_code": "health_check_timeout",
                    "provider": provider,
                    "model": model_name or model_string,
                    "timeout_seconds": int(_LLM_HEALTH_TIMEOUT_S),
                },
            },
        )
    except HTTPException as he:
        logger.error("LLM health check failed for %s model %s: %s", provider, model_string, error_text(he))
        return _http_exception_response(he)
    except Exception as e:
        # The admin who ran the check is shown why; only a failure of PipesHub's own is an ERROR.
        _log_health_failure(
            logger, e, "LLM health check failed for %s model %s (%s): %s",
            provider, model_string, friendly_name, e,
        )
        if check_effort and provider_error_code(e) == "invalid_request":
            refused = _custom_effort_refused(e, llm_config, model_name)
            if refused is not None:
                return refused
        return await _model_setup_failed_response("chat model", llm_config, model_name or model_string, e)


async def _check_one_llm(
    llm_config: dict, model_name: str, logger: Logger,
) -> "dict[str, Any] | JSONResponse":
    """Probe a single model. Returns its capabilities, or the JSONResponse to
    return to the caller when the model itself is the problem."""
    provider = llm_config.get("provider", "")
    configuration = llm_config.get("configuration") or {}
    is_multimodal = bool(
        llm_config.get("isMultimodal", False) or configuration.get("isMultimodal", False)
    )
    # A documented "no image input" (C13.03) is answered from the rows, without a call to the provider.
    if is_multimodal and model_capabilities(model_name, configuration.get("endpoint")).image_input is False:
        return _config_error(
            "This model's endpoint does not accept image input.",
            llm_config,
            model_name,
            hint="Uncheck Multimodal for this model, or choose a vision model.",
        )

    llm_model = await asyncio.to_thread(
        get_generator_model, provider=provider, config=_unstamped(llm_config), model_name=model_name,
    )
    logger.debug("Generator model created for %s", model_name)

    # Text first: it establishes that the model answers at all, which is what
    # makes a later image failure interpretable.
    text_response = await _invoke_with_timeout(llm_model, _TEXT_PROBE, _LLM_HEALTH_TIMEOUT_S)
    sample = _response_text(text_response)
    if not sample:
        return _config_error(
            "Model accepted the request but returned an empty response",
            llm_config, model_name,
        )

    # The remaining probes are independent; run them together so a slow model
    # (a "pro" tier can take a minute per call) is not charged for each in turn.
    image_error, tool_calling, streaming = await _gather_or_cancel(
        _probe_vision(llm_model, logger) if is_multimodal else _no_probe(),
        _check_tool_calling(llm_model, logger),
        _check_streaming(llm_model, logger),
    )
    if image_error is not None:
        return _config_error(
            image_error,
            llm_config,
            model_name,
            hint="Uncheck Multimodal for this model, or choose a vision model.",
        )

    return {
        "model": model_name,
        "sample": sample,
        "tool_calling": tool_calling,
        "streaming": streaming,
    }


async def _no_probe() -> None:
    return None


async def _gather_or_cancel(*probes: Awaitable[Any]) -> list[Any]:
    """Like gather, but a raising probe cancels the others instead of leaving them
    calling the provider. The original exception is re-raised unchanged, so callers'
    TimeoutError / HTTPException handlers still match (a TaskGroup would wrap it)."""
    tasks = [asyncio.ensure_future(probe) for probe in probes]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _probe_vision(llm_model: BaseChatModel, logger: Logger) -> str | None:
    """None when the model demonstrably read the image, else why not.

    The probe carries a question alongside the image: a bare image block lets a
    model that ignored it still return something, and some gateways reject an
    image-only user turn outright.
    """
    message = HumanMessage(content=[
        {"type": "text", "text": _IMAGE_PROBE},
        {"type": "image_url", "image_url": {"url": _get_test_image()}},
    ])
    try:
        response = await _invoke_with_timeout(llm_model, [message], _LLM_HEALTH_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise
    except Exception as image_error:
        if _is_capability_error(image_error):
            logger.info("Model rejected image input: %s", error_text(image_error))
            return "Model doesn't support images/vision."
        # Rate limit, gateway 5xx, auth: says nothing about vision support, so
        # reporting "no vision" here would tell the admin to disable a
        # capability the model may well have.
        _log_health_failure(logger, image_error, "Image probe failed for a reason unrelated to vision: %s", image_error)
        raise

    if not _response_text(response):
        return "Model accepted the image but returned an empty response"
    logger.info("Image probe passed")
    return None


def _is_multimodal(config: dict) -> bool:
    """The deployment's own multimodal flag, in either of the two shapes the
    Node config manager sends it."""
    return bool(
        config.get("isMultimodal", False)
        or (config.get("configuration") or {}).get("isMultimodal", False)
    )


async def _probe_image_embedding(
    embedding_config: dict, model_name: str, text_dimension: int, logger: Logger,
    *, dense_embeddings: Embeddings,
) -> str | None:
    """None when this model really can embed an image, else why it cannot.
    Raises `_ImageEmbeddingSettingsError` when the settings are at fault.

    `dense_embeddings` is the checked text model, built again with no SDK
    retries; Voyage's image provider embeds through it.

    Uses the same `MultimodalEmbeddingFactory` the indexing pipeline uses, so a
    provider with no implementation is caught here rather than by images
    quietly missing from the index.
    """
    from app.services.embeddings.multimodal.config import MultimodalProviderConfig
    from app.services.embeddings.multimodal.factory import (
        MultimodalEmbeddingFactory,
        configured_base_url,
    )
    from app.utils.aimodels import (
        AMBIENT_MULTIMODAL_PROVIDERS,
        _ambient_cloud_credentials_allowed,
    )

    provider = embedding_config.get("provider", "")
    configuration = embedding_config.get("configuration") or {}
    try:
        multimodal_provider = MultimodalEmbeddingFactory.create(
            MultimodalProviderConfig(
                provider=provider,
                model_name=model_name,
                api_key=configuration.get("apiKey"),
                base_url=configured_base_url(provider, configuration),
                locality=embedding_config.get("locality"),
                region_name=configured_region(provider, configuration),
                aws_access_key_id=configuration.get("awsAccessKeyId"),
                aws_secret_access_key=configuration.get("awsAccessSecretKey"),
                # A request body carries no model entry, so it is unstamped.
                allow_ambient_credentials=(
                    provider in AMBIENT_MULTIMODAL_PROVIDERS
                    and _ambient_cloud_credentials_allowed({"provider": provider, "configuration": configuration})
                ),
                embedding_size=text_dimension,
                dense_embeddings=dense_embeddings,
                logger=logger,
            )
        )
    except Exception as exc:
        logger.warning("Could not build a multimodal embedding provider: %s", error_text(exc))
        raise _ImageEmbeddingSettingsError(_IMAGE_EMBEDDING_SETUP_FAILED) from exc

    if multimodal_provider is None or not multimodal_provider.supports_multimodal():
        return (
            f"Provider '{provider}' has no image-embedding support in PipesHub, "
            "so images would never be indexed for this model."
        )

    try:
        results = await asyncio.wait_for(
            multimodal_provider.embed_images([_get_test_image()]),
            timeout=_LLM_HEALTH_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        raise
    except Exception as exc:
        if _is_capability_error(exc):
            logger.info("Model rejected image embedding: %s", error_text(exc))
            return "Model cannot embed images."
        raise

    first = results[0] if results else None
    embedding = getattr(first, "embedding", None)
    if not embedding:
        # Providers report failed calls here (a 401, a bad endpoint), not only refusals.
        logger.warning("Image embedding probe returned no embedding: %s", getattr(first, "error", None))
        raise _ImageEmbeddingSettingsError(_IMAGE_EMBEDDING_RETURNED_NOTHING)
    if len(embedding) != text_dimension:
        # A collection holds one vector width; text and image points must agree.
        return (
            f"Image embeddings are {len(embedding)}-dimensional but text embeddings "
            f"are {text_dimension}-dimensional; both share one collection."
        )
    return None


async def _check_collection_compatibility(
    request: Request, dense_embeddings: Embeddings, embedding_dimension: int, logger: Logger,
    new_config: dict | None = None,
) -> JSONResponse | None:
    """Run the bulk route's collection guard for a single-model check.

    Returns the response to send when the change is refused, else None. A
    vector store that is unreachable is not this check's problem -- the guard
    itself already treats connectivity errors as non-fatal.
    """
    try:
        retrieval_service = await request.app.container.retrieval_service()
    except Exception:
        logger.debug("No retrieval service available; skipping collection check", exc_info=True)
        return None

    try:
        await check_collection_info(
            retrieval_service, dense_embeddings, embedding_dimension, logger,
            new_config=new_config,
        )
    except HTTPException as he:
        detail = he.detail if isinstance(he.detail, dict) else {"message": str(he.detail)}
        detail.setdefault("message", detail.get("error", "Embedding model change refused"))
        return JSONResponse(status_code=he.status_code, content=detail)
    return None


async def perform_embedding_health_check(
    request: Request,
    embedding_config: dict,
    logger: Logger,
) -> JSONResponse:
    """Perform health check for embedding models"""
    try:
        logger.info(f"Performing embedding health check for {embedding_config.get('provider')} with configuration model {embedding_config.get('configuration', {}).get('model', '')}")
        model_string = embedding_config.get("configuration", {}).get("model", "")
        model_names = iter_model_names(embedding_config.get("configuration"))

        if not model_names:
            logger.error("No valid model names in configuration for %s", embedding_config.get("provider"))
            return _config_error(
                "No valid model names found in configuration", embedding_config, model_string,
            )

        checked: JSONResponse | None = None
        active_model: Embeddings | None = None
        active_dimension = 0
        for model_index, model_name in enumerate(model_names):
            # Create embedding model
            embedding_model = await asyncio.to_thread(
                get_embedding_model,
                provider=embedding_config.get("provider"),
                config=_unstamped(embedding_config),
                model_name=model_name,
            )

            # Test with sample texts
            test_texts = [
                "This is a health check test.",
            ]

            # The first call may trigger a large model download (e.g. ~1.9 GB
            # for nomic-embed-text-v2-moe), so we allow a generous timeout.
            # Subsequent health checks hit the cached model and return quickly.
            HEALTH_CHECK_TIMEOUT = 600.0

            try:
                test_embeddings = await _embed_with_timeout(
                    embedding_model, test_texts, HEALTH_CHECK_TIMEOUT,
                )

                logger.info(f"Test embeddings length: {len(test_embeddings)}")
                if not test_embeddings:
                    logger.error("Embedding model returned empty results for %s", embedding_config.get("provider"))
                    return _config_error(
                        "Embedding model returned empty results", embedding_config, model_name,
                    )

                # Validate embedding dimensions. The result of this comparison
                # used to be discarded, which made it look like a check while
                # letting a ragged response through to the vector store.
                embedding_dimension = len(test_embeddings[0])
                if any(len(emb) != embedding_dimension for emb in test_embeddings):
                    return _config_error(
                        "Embedding model returned vectors of differing sizes",
                        embedding_config, model_name,
                    )

                # A provider that silently ignores a `dimensions` override would
                # otherwise build a collection of the wrong width, discovered only
                # when the first query returns nothing.
                requested = embedding_config.get("configuration", {}).get("dimensions")
                if isinstance(requested, int) and requested > 0 and requested != embedding_dimension:
                    return _config_error(
                        f"Model ignored the requested dimensions: asked for {requested}, "
                        f"got {embedding_dimension}",
                        embedding_config, model_name,
                    )

                # `isMultimodal` on an embedding model is what makes indexing send
                # images down the image-embedding path at all, and only a handful
                # of providers implement one. Claiming it without checking means
                # images silently never get indexed
                # (`vectorstore._process_image_embeddings` warns and returns []).
                if _is_multimodal(embedding_config):
                    try:
                        image_error = await _probe_image_embedding(
                            embedding_config, model_name, embedding_dimension, logger,
                            # Built like the text model but with no SDK retries: the image call's
                            # one retry layer is the embedding gateway, as in indexing.
                            dense_embeddings=await asyncio.to_thread(
                                get_embedding_model,
                                provider=embedding_config.get("provider"),
                                config=_unstamped(embedding_config),
                                model_name=model_name,
                                sdk_retries=0,
                            ),
                        )
                    except _ImageEmbeddingSettingsError as exc:
                        return _config_error(exc.message, embedding_config, model_name)
                    if image_error is not None:
                        return _config_error(
                            image_error, embedding_config, model_name,
                            hint="Uncheck Multimodal for this model, or choose one that embeds images.",
                        )

                if model_index == 0:
                    active_model = embedding_model
                    active_dimension = embedding_dimension

                checked = JSONResponse(
                    status_code=200,
                    content={
                        "status": "healthy",
                        "message": f"Embedding model is responding. Sample embedding size: {embedding_dimension}",
                        "capabilities": {
                            "multimodal": _is_multimodal(embedding_config),
                            "dimensions": embedding_dimension,
                        },
                        "timestamp": get_epoch_timestamp_in_ms(),
                    },
                )
            except asyncio.TimeoutError:
                logger.error(
                    "Embedding health check timed out for %s model %s (timeout=%.0fs). "
                    "If the model is downloading for the first time, retry after it finishes.",
                    embedding_config.get("provider"),
                    embedding_config.get("configuration", {}).get("model", ""),
                    HEALTH_CHECK_TIMEOUT,
                )
                return JSONResponse(
                    status_code=504,
                    content={
                        "status": "error",
                        "message": (
                            "Embedding health check timed out. "
                            "If this is the first run, the model may still be downloading. "
                            "Please wait for the download to complete and try again."
                        ),
                        "details": {
                            "provider": embedding_config.get("provider"),
                            "model": model_name,
                            "timeout_seconds": int(HEALTH_CHECK_TIMEOUT),
                        },
                    },
                )
        if checked is None or active_model is None:
            return _config_error(
                "No valid model names found in configuration", embedding_config, model_string,
            )
        # Only the model that will embed once saved may resize the collection.
        if embedding_config.get("becomesActive", True):
            collection_error = await _check_collection_compatibility(
                request, active_model, active_dimension, logger, new_config=embedding_config,
            )
            if collection_error is not None:
                return collection_error
        return checked
    except HTTPException as he:
        return _http_exception_response(he)
    except Exception as e:
        logger.error(f"Embedding health check failed for {embedding_config.get('provider')} with model {embedding_config.get('configuration', {}).get('model', '')} ({embedding_config.get('modelFriendlyName', '')}): {error_text(e)}", exc_info=True)
        return await _model_setup_failed_response(
            "embedding model", embedding_config,
            (embedding_config.get("configuration") or {}).get("model") or "", e,
        )


class ModelNotListedError(LookupError):
    """The endpoint answered, and its model list does not hold the configured model."""


def _raise_for_probe_status(resp: httpx.Response, probe: str) -> None:
    """Raise httpx's own status error for a failed credential or health probe, so the failure is classed by the
    provider's status (a 401 as a rejected key, a 404 or 422 as a refusal of the settings, a 5xx as the provider's
    fault) rather than by our wording."""
    if resp.status_code >= 400:
        raise httpx.HTTPStatusError(
            f"{probe} returned HTTP {resp.status_code}", request=resp.request, response=resp,
        )


async def _probe_openai_listed_model(
    configuration: dict, model_name: str, provider: str | None = None, *, model: tuple[str, dict] | None = None,
) -> None:
    """Confirm ``model_name`` exists on an OpenAI-compatible ``/v1/models`` API.

    ``models.retrieve`` is the cheap check. Servers that don't implement it
    fall back to listing. A list payload with no ``data`` attribute (tests,
    or a server that returns a bare acknowledgement) is treated as reachable
    rather than as an empty catalog.
    """
    from openai import AsyncOpenAI

    from app.utils.aimodels import (
        _ambient_cloud_credentials_allowed,
        _server_key_would_leave,
    )

    kwargs = openai_async_client_kwargs(configuration)
    if model is not None:
        # The AI mode's guards for this model (``app/ai_mode/guard.py``): no probe to a non-local model, or through a
        # proxy, in a Private mode.
        from app.ai_mode.guard import guard_http_client
        from app.services.model_identity.transport.instrument import model_http_client

        model_type, entry = model
        client = kwargs.setdefault("http_client", model_http_client("", None))
        guard_http_client(client, model_type, str(provider or entry.get("provider") or ""), entry)
    # Keyless OpenAI-compatible servers (LocalAI, Kokoro, vLLM) have no key.
    # The image, TTS, and STT builders use this same placeholder. A configured
    # key wins. OPENAI_API_KEY from the environment is only sent to OpenAI
    # itself (https), whatever the provider: this client reads OPENAI_API_KEY for each.
    if not kwargs.get("api_key") and (
        not os.environ.get("OPENAI_API_KEY")
        or _server_key_would_leave("openAI", configuration)
        or not _ambient_cloud_credentials_allowed({"provider": provider, "configuration": configuration})
    ):
        kwargs["api_key"] = "not-needed"
    client = AsyncOpenAI(**kwargs)
    try:
        retrieve = getattr(getattr(client, "models", None), "retrieve", None)
        if retrieve is not None:
            try:
                found = await asyncio.wait_for(retrieve(model_name), timeout=30.0)
                if getattr(found, "id", None) == model_name:
                    return
            except Exception:
                pass
        page = await asyncio.wait_for(client.models.list(), timeout=30.0)
        data = getattr(page, "data", None)
        if data is None:
            return
        ids = {getattr(item, "id", None) for item in data}
        if model_name not in ids:
            raise ModelNotListedError(f"Model '{model_name}' is not available on this endpoint")
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            await close()


async def perform_image_generation_health_check(
    model_config: dict,
    logger: Logger,
) -> JSONResponse:
    """Validate credentials for an image-generation provider.

    We deliberately do **not** call ``generate()``: the underlying APIs meter
    per-image cost and have strict rate limits. Instead we build a provider
    client, call a cheap listing/get endpoint, and surface the result in the
    same envelope used by the LLM/embedding health checks.
    """
    provider = model_config.get("provider")
    configuration = model_config.get("configuration") or {}
    model_string = configuration.get("model", "")
    model_names = iter_model_names(configuration)

    if not model_names:
        return _config_error(_MODEL_NAME_MISSING, model_config, model_string, error_code="invalid_request")

    for model_name in model_names:
        try:
            adapter = get_image_generation_model(
                provider=provider,
                config=_unstamped(model_config),
                model_name=model_name,
            )
        except Exception as e:
            logger.error(
                "Image generation health check failed to build adapter for "
                f"{provider}/{model_name}: {error_text(e)}", exc_info=True,
            )
            return await _model_setup_failed_response("image model", model_config, model_name, e)

        try:
            if provider in (
                ImageGenerationProvider.OPENAI.value,
                ImageGenerationProvider.OPENAI_COMPATIBLE.value,
            ):
                await _probe_openai_listed_model(configuration, model_name, provider, model=("imageGeneration", model_config))
            elif provider == ImageGenerationProvider.GEMINI.value:
                from google import genai

                client = genai.Client(api_key=configuration["apiKey"])
                await asyncio.wait_for(
                    client.aio.models.get(model=model_name),
                    timeout=30.0,
                )
            elif provider == ImageGenerationProvider.OPENROUTER.value:
                from app.config.constants.ai_models import OPENROUTER_BASE_URL

                async with httpx.AsyncClient(timeout=30.0) as http_client:
                    resp = await http_client.get(
                        f"{OPENROUTER_BASE_URL}/auth/key",
                        headers={"Authorization": f"Bearer {configuration['apiKey']}"},
                    )
                    _raise_for_probe_status(resp, "OpenRouter credential check")
            elif provider == ImageGenerationProvider.LITELLM_PROXY.value:
                endpoint = configuration.get("endpoint", "").rstrip("/")
                headers: dict[str, str] = {}
                api_key = configuration.get("apiKey")
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                async with httpx.AsyncClient(timeout=30.0) as http_client:
                    resp = await http_client.get(f"{endpoint}/health", headers=headers)
                    _raise_for_probe_status(resp, "LiteLLM Proxy health check")
            else:
                return JSONResponse(
                    status_code=400,
                    content={
                        "status": "error",
                        "message": f"Unsupported image generation provider: {provider}",
                    },
                )

            checked = JSONResponse(
                status_code=200,
                content={
                    "status": "healthy",
                    "message": "Image generation provider is reachable",
                    "details": {"provider": provider, "model": model_name},
                },
            )
        except Exception as e:
            logger.error(
                f"Image generation health check failed for {provider}/{model_name}: {error_text(e)}",
                exc_info=True,
            )
            return await _model_setup_failed_response("image model", model_config, model_name, e)

    return checked


async def perform_tts_health_check(
    model_config: dict,
    logger: Logger,
) -> JSONResponse:
    """Validate credentials for a Text-to-Speech provider.

    We build the adapter and run a minimal cheap round-trip (short
    synthesis) so configuration errors surface immediately.
    """
    provider = model_config.get("provider")
    configuration = model_config.get("configuration") or {}
    model_string = configuration.get("model", "")
    model_names = iter_model_names(configuration)

    if not model_names:
        return _config_error(_MODEL_NAME_MISSING, model_config, model_string, error_code="invalid_request")

    for model_name in model_names:
        try:
            adapter = get_tts_model(
                provider=provider,
                config=_unstamped(model_config),
                model_name=model_name,
            )
        except Exception as e:
            logger.error(
                f"TTS health check failed to build adapter for {provider}/{model_name}: {error_text(e)}",
                exc_info=True,
            )
            return await _model_setup_failed_response("speech model", model_config, model_name, e)

        try:
            if provider in (
                TTSProvider.OPENAI.value,
                TTSProvider.OPENAI_COMPATIBLE.value,
            ):
                await _probe_openai_listed_model(configuration, model_name, provider, model=("tts", model_config))
            elif provider == TTSProvider.GEMINI.value:
                # The adapter only calls Gemini when it synthesizes, so check the key and model here.
                from google import genai

                client = genai.Client(api_key=configuration["apiKey"])
                await asyncio.wait_for(
                    client.aio.models.get(model=model_name),
                    timeout=30.0,
                )
            elif provider == TTSProvider.OPENROUTER.value:
                from app.config.constants.ai_models import OPENROUTER_BASE_URL

                async with httpx.AsyncClient(timeout=30.0) as http_client:
                    resp = await http_client.get(
                        f"{OPENROUTER_BASE_URL}/auth/key",
                        headers={"Authorization": f"Bearer {configuration['apiKey']}"},
                    )
                    _raise_for_probe_status(resp, "OpenRouter credential check")
            elif provider == TTSProvider.LITELLM_PROXY.value:
                endpoint = configuration.get("endpoint", "").rstrip("/")
                headers = {}
                api_key = configuration.get("apiKey")
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                async with httpx.AsyncClient(timeout=30.0) as http_client:
                    resp = await http_client.get(f"{endpoint}/health", headers=headers)
                    _raise_for_probe_status(resp, "LiteLLM Proxy health check")
            else:
                return JSONResponse(
                    status_code=400,
                    content={
                        "status": "error",
                        "message": f"Unsupported TTS provider: {provider}",
                    },
                )

            checked = JSONResponse(
                status_code=200,
                content={
                    "status": "healthy",
                    "message": "TTS provider is reachable",
                    "details": {"provider": provider, "model": model_name},
                },
            )
        except Exception as e:
            logger.error(
                f"TTS health check failed for {provider}/{model_name}: {error_text(e)}",
                exc_info=True,
            )
            return await _model_setup_failed_response("speech model", model_config, model_name, e)

    return checked


async def perform_stt_health_check(
    model_config: dict,
    logger: Logger,
) -> JSONResponse:
    """Validate an STT provider.

    For OpenAI we list models; for Gemini we fetch model metadata via the
    Google GenAI SDK (same pattern as image generation). For the local
    ``whisper`` provider we verify ``faster-whisper`` is importable (weights
    stay lazy-loaded). For ``wispr`` we require ``ffmpeg`` on PATH for the
    server-side transcode step.
    """
    provider = model_config.get("provider")
    configuration = model_config.get("configuration") or {}
    model_string = configuration.get("model", "")
    model_names = iter_model_names(configuration)

    if not model_names:
        return _config_error(_MODEL_NAME_MISSING, model_config, model_string, error_code="invalid_request")

    for model_name in model_names:
        try:
            adapter = get_stt_model(
                provider=provider,
                config=_unstamped(model_config),
                model_name=model_name,
            )
        except Exception as e:
            logger.error(
                f"STT health check failed to build adapter for {provider}/{model_name}: {error_text(e)}",
                exc_info=True,
            )
            return await _model_setup_failed_response("speech-to-text model", model_config, model_name, e)

        try:
            if provider in (
                STTProvider.OPENAI.value,
                STTProvider.OPENAI_COMPATIBLE.value,
            ):
                await _probe_openai_listed_model(configuration, model_name, provider, model=("stt", model_config))
            elif provider == STTProvider.WHISPER.value:
                try:
                    import importlib.util

                    if importlib.util.find_spec("faster_whisper") is None:
                        return JSONResponse(
                            status_code=500,
                            content={
                                "status": "error",
                                "message": (
                                    "The 'faster-whisper' package is not installed. "
                                    "Install dependencies or reinstall the service to "
                                    "use the local Whisper STT provider."
                                ),
                                "details": {"provider": provider, "model": model_name},
                            },
                        )
                except Exception as exc:  # pragma: no cover - defensive
                    logger.error("Failed to probe faster-whisper: %s", error_text(exc), exc_info=True)
                    return JSONResponse(
                        status_code=500,
                        content={
                            "status": "error",
                            "message": (
                                "Couldn't check the local Whisper install. Reinstall the "
                                "service's dependencies, then try again."
                            ),
                            "details": {"provider": provider, "model": model_name},
                        },
                    )
            elif provider == STTProvider.GEMINI.value:
                from google import genai

                client = genai.Client(api_key=configuration["apiKey"])
                await asyncio.wait_for(
                    client.aio.models.get(model=model_name),
                    timeout=30.0,
                )
            elif provider == STTProvider.WISPR.value:
                if shutil.which("ffmpeg") is None:
                    return JSONResponse(
                        status_code=500,
                        content={
                            "status": "error",
                            "message": (
                                "The 'wispr' STT provider requires ffmpeg on PATH "
                                "to transcode audio to 16 kHz WAV. Install ffmpeg "
                                "on the backend host and retry."
                            ),
                            "details": {"provider": provider, "model": model_name},
                        },
                    )
            elif provider == STTProvider.OPENROUTER.value:
                from app.config.constants.ai_models import OPENROUTER_BASE_URL

                async with httpx.AsyncClient(timeout=30.0) as http_client:
                    resp = await http_client.get(
                        f"{OPENROUTER_BASE_URL}/auth/key",
                        headers={"Authorization": f"Bearer {configuration['apiKey']}"},
                    )
                    _raise_for_probe_status(resp, "OpenRouter credential check")
            elif provider == STTProvider.LITELLM_PROXY.value:
                endpoint = configuration.get("endpoint", "").rstrip("/")
                headers = {}
                api_key = configuration.get("apiKey")
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                async with httpx.AsyncClient(timeout=30.0) as http_client:
                    resp = await http_client.get(f"{endpoint}/health", headers=headers)
                    _raise_for_probe_status(resp, "LiteLLM Proxy health check")
            else:
                return JSONResponse(
                    status_code=400,
                    content={
                        "status": "error",
                        "message": f"Unsupported STT provider: {provider}",
                    },
                )

            checked = JSONResponse(
                status_code=200,
                content={
                    "status": "healthy",
                    "message": "STT provider is reachable",
                    "details": {"provider": provider, "model": model_name},
                },
            )
        except Exception as e:
            logger.error(
                f"STT health check failed for {provider}/{model_name}: {error_text(e)}",
                exc_info=True,
            )
            return await _model_setup_failed_response("speech-to-text model", model_config, model_name, e)

    return checked


async def perform_decision_health_check(model_config: dict, logger: Logger) -> JSONResponse:
    """Ask each configured decision model one yes/no question.

    A real call proves the key, the model and that the endpoint speaks the decision API.
    """
    provider = model_config.get("provider")
    configuration = model_config.get("configuration") or {}
    model_names = iter_model_names(configuration)
    if not model_names:
        return _config_error(
            "Enter the decision model's name, then try again.",
            model_config, "", error_code="invalid_request",
        )

    checked: JSONResponse | None = None
    for model_name in model_names:
        try:
            model = get_decision_model(provider=provider, config=_unstamped(model_config), model_name=model_name)
        except Exception as e:
            logger.error(f"Decision health check failed to build {provider}/{model_name}: {error_text(e)}", exc_info=True)
            return await _model_setup_failed_response("decision model", model_config, model_name, e)
        try:
            # One attempt: the client's own timeout then decides, not a retry loop
            # that would outlast the admin's wait.
            result = await model.decide(
                "Hello, can you help me?",
                [PredicateQuestion(name="is_greeting", instructions="Is this message a greeting?")],
                max_attempts=1,
            )
            answer = result.answers["is_greeting"]
            if answer.refused or answer.missing or answer.probability is None:
                return _config_error(
                    f"{_provider_display_name(provider)} answered, but not with a usable decision. "
                    "Check that the model and endpoint serve the decision API, then try again.",
                    model_config, model_name, error_code="invalid_response",
                )
            checked = JSONResponse(
                status_code=200,
                content={
                    "status": "healthy",
                    "message": "Decision model is reachable",
                    "details": {"provider": provider, "model": model_name},
                },
            )
        except Exception as e:
            logger.error(f"Decision health check failed for {provider}/{model_name}: {error_text(e)}", exc_info=True)
            return await _model_setup_failed_response("decision model", model_config, model_name, e)
    return checked


async def _check_embedding(request: Request, model_config: dict, logger: Logger) -> JSONResponse:
    return await perform_embedding_health_check(request, model_config, logger)


async def _check_llm(_request: Request, model_config: dict, logger: Logger) -> JSONResponse:
    response = await perform_llm_health_check(model_config, logger)
    if getattr(response, "status_code", None) == 200:
        await _probe_local_endpoint(model_config, logger)
    return response


async def _check_image(_request: Request, model_config: dict, logger: Logger) -> JSONResponse:
    return await perform_image_generation_health_check(model_config, logger)


async def _check_tts(_request: Request, model_config: dict, logger: Logger) -> JSONResponse:
    return await perform_tts_health_check(model_config, logger)


async def _check_stt(_request: Request, model_config: dict, logger: Logger) -> JSONResponse:
    return await perform_stt_health_check(model_config, logger)


async def _check_decision(_request: Request, model_config: dict, logger: Logger) -> JSONResponse:
    return await perform_decision_health_check(model_config, logger)


_HEALTH_CHECKERS = {
    "embedding": _check_embedding,
    "llm": _check_llm,
    "imageGeneration": _check_image,
    "tts": _check_tts,
    "stt": _check_stt,
    "decision": _check_decision,
}


@router.post("/health-check/{model_type}")
async def health_check(request: Request, model_type: str, model_config: dict = Body(...)) -> JSONResponse:
    """Health check endpoint to validate the health of the application."""

    logger = request.app.container.logger()
    # The caller saves the endpoint the check returns (Node's add and edit), so a missing /v1 may be fixed for it.
    save_corrected = model_config.pop("correctEndpoint", False) is True
    try:
        logger.info(f"Health check endpoint called for {model_type}")

        refusal = await _settings_refusal(model_type, model_config)
        if refusal is not None:
            return refusal

        checker = _HEALTH_CHECKERS.get(model_type)
        if checker is None:
            logger.error("No health check implemented for model type %r", model_type)
            return JSONResponse(
                status_code=400,
                content={
                    "status": "error",
                    "message": (
                        f"No health check exists for model type '{model_type}'. "
                        f"Supported types: {', '.join(sorted(SUPPORTED_HEALTH_CHECK_TYPES))}."
                    ),
                    "details": {"modelType": model_type},
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )
        response = await checker(request, model_config, logger)
        # An embedding check can rebuild empty vector collections for the model, so it is not rerun for a URL nobody saves.
        recheck_has_effects = model_type == "embedding" and not save_corrected
        return await _with_v1_endpoint(
            model_type, model_config, response,
            None if recheck_has_effects else (lambda config: checker(request, config, logger)),
            save_corrected=save_corrected,
        )

    except Exception as e:
        logger.error("Health check failed: %s", type(e).__name__, exc_info=True)
        return JSONResponse(
            status_code=500,
            content={
                "status": "not healthy",
                "message": HEALTH_CHECK_FAILED_MESSAGE,
                "error": HEALTH_CHECK_FAILED_MESSAGE,
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )

