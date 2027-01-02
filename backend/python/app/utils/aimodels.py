
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import math
import os
import re
import socket
from dataclasses import dataclass
from enum import Enum
from operator import attrgetter
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterable,
    Literal,
    Mapping,
    TypeVar,
    get_args,
    get_origin,
)
from urllib.parse import ParseResult, urlparse, urlsplit

if TYPE_CHECKING:
    from botocore.client import BaseClient
    from botocore.config import Config as BotocoreConfig

import httpx
from langchain_core.embeddings.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel

from app.config.constants.ai_models import (
    ATLASCLOUD_BASE_URL,
    AZURE_EMBEDDING_API_VERSION,
    DEFAULT_REASONING_EFFORT,
    EMBEDDING_SERVER_REQUEST_TIMEOUT_SECONDS,
    OPENROUTER_BASE_URL,
    REASONING_EFFORT_VALUES,
    REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
    AzureOpenAILLM,
    fallback_embedding_model,
    iter_model_names,
)
from app.core.org_context import spawn_in_request
from app.services.model_identity.transport.client_paths import (
    OPENAI_RESOURCE_CLIENTS,
    OPENAI_ROOT_CLIENTS,
    OWN_CLIENTS,
)
from app.utils.cloud_identity import (
    AUTH_METHOD_FIELD,
    azure_async_token_provider,
    azure_token_provider,
    google_application_default_credentials,
    uses_server_identity,
)
from app.utils.embedding_server_client import get_embedding_server_embeddings
from app.utils.env_utils import env_int
from app.utils.error_class import error_text
from app.utils.llm_api_mode_store import (
    REASONING_MANDATORY_FALLBACK_EFFORT,
    LLMApiMode,
    get_llm_api_mode_store,
)
from app.utils.logger import create_logger
from app.utils.model_egress import (
    address_refusal,
    env_proxy_applies,
    guard_botocore_client,
    guard_httpx_client,
    guarded_async_client,
    is_platform_endpoint,
    parse_answers,
    private_allowed_for,
)
from app.utils.openai_hosts import is_openai_api_url
from app.utils.url_fetcher import (
    PRIVATE_ADDRESS_SWITCH_ENV,
    IPAddress,
    _ip_is_blocked,
    announce_refused,
    is_never_allowed_address,
    literal_ip,
    private_addresses_blocked,
)

_SdkModel = TypeVar("_SdkModel")



def _decorate_chat_model(model, provider, model_name, config):  # noqa: ANN001, ANN202
    # Imported here: edition_services pulls in connector and graph code that
    # every service using this module should not have to load.
    from app.ai_mode.guard import install_ai_mode_guards
    from app.edition_services import decorate_chat_model
    from app.services.model_identity.transport.instrument import instrument_model
    from app.utils.model_call_events import announce_chat_model
    from app.utils.refused_effort import recover_refused_efforts

    # Before the edition decorators, so they wrap a model that already carries identity, the AI mode's guards and
    # announces its calls.
    guarded = install_ai_mode_guards(instrument_model(model, provider, config), "llm", provider, config)
    # Last on the HTTP clients: the steps before may replace one by a copy.
    recover_refused_efforts(guarded)
    model = announce_chat_model(guarded, provider, model_name, config)
    return decorate_chat_model(model, provider, model_name, config)


def _decorate_embeddings(
    embeddings: Embeddings, provider: str, model_name: str | None, config: dict[str, Any]
) -> Embeddings:
    from app.ai_mode.guard import install_ai_mode_guards
    from app.edition_services import decorate_embeddings
    from app.services.model_identity.transport.instrument import instrument_model
    from app.utils.embedding_response_adapter import decode_embedding_responses
    from app.utils.model_call_events import announce_embeddings

    # Every OpenAI-protocol embeddings client decodes its responses off the event loop (see the adapter's docstring);
    # the decoder sends through the SDK's own client, so the AI-mode guards installed on it still see every request.
    inner = install_ai_mode_guards(
        instrument_model(decode_embedding_responses(embeddings), provider, config), "embedding", provider, config
    )
    # Inside the rate limit, so each call announced is one the provider served and its time excludes waiting for the limit.
    inner = announce_embeddings(inner, provider, model_name, config)
    configuration = config.get("configuration") or {}
    if is_local_cpu_embedding_provider(
        provider, configuration.get("endpoint"), rate_limit_of(configuration), on_gpu=served_on_gpu(configuration)
    ):
        # Local hardware is not a provider with a rate limit: nothing to charge and nothing to wait for.
        return decorate_embeddings(inner, provider, model_name, config)
    # Every remote client charges what it sends to its provider key (a pass-through while no limit is configured).
    from app.services.llm_gateway.embed_rate import attach, mark_rate_adapter

    limited = attach(inner, provider, config, model_name)
    outer = decorate_embeddings(limited, provider, model_name, config)
    mark_rate_adapter(outer, limited)
    return outer

def coerce_message_content_to_text(content: Any) -> str:
    """Normalize a LangChain message ``content`` value to plain text.

    Most providers return ``content`` as a string, but some (e.g. Gemini) return
    a list of content blocks — strings and/or ``{"type": "text", "text": ...}``
    dicts. Concatenate the textual parts so downstream string handling does not
    break with ``'list' object has no attribute 'strip'``. Non-text blocks (such
    as image parts) are ignored rather than stringified.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text)
            elif block is not None:
                parts.append(str(block))
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


class ModelType(str, Enum):
    LLM = "llm"
    EMBEDDING = "embedding"
    OCR = "ocr"
    SLM = "slm"
    REASONING = "reasoning"
    MULTIMODAL = "multiModal"
    IMAGE_GENERATION = "imageGeneration"
    TTS = "tts"
    STT = "stt"

class EmbeddingProvider(Enum):
    ANTHROPIC = "anthropic"
    AWS_BEDROCK = "bedrock"
    AZURE_AI = "azureAI"
    AZURE_OPENAI = "azureOpenAI"
    COHERE = "cohere"
    DEFAULT = "default"
    FIREWORKS = "fireworks"
    GEMINI = "gemini"
    HUGGING_FACE = "huggingFace"
    JINA_AI = "jinaAI"
    LITELLM_PROXY = "litellmProxy"
    LM_STUDIO = "lmStudio"
    MISTRAL = "mistral"
    OLLAMA = "ollama"
    OPENAI = "openAI"
    OPENAI_COMPATIBLE = "openAICompatible"
    OPENROUTER = "openRouter"
    SENTENCE_TRANSFOMERS = "sentenceTransformers"
    TOGETHER = "together"
    VERTEX_AI = "vertexAI"
    VOYAGE = "voyage"

LOCAL_CPU_EMBEDDING_PROVIDERS = frozenset({
    EmbeddingProvider.DEFAULT.value,
    EmbeddingProvider.HUGGING_FACE.value,
    EmbeddingProvider.SENTENCE_TRANSFOMERS.value,
})

# These speak a hosted-API protocol but are usually pointed at a server the
# operator runs themselves. Whether they are as slow as the built-in embedding
# server depends on where the endpoint points, not on the provider name — so
# they are resolved per-endpoint by ``is_local_cpu_embedding_provider``.
SELF_HOSTABLE_EMBEDDING_PROVIDERS = frozenset({
    EmbeddingProvider.LITELLM_PROXY.value,
    EmbeddingProvider.LM_STUDIO.value,
    EmbeddingProvider.OLLAMA.value,
    EmbeddingProvider.OPENAI_COMPATIBLE.value,
})

_LOCAL_HOSTNAME_SUFFIXES = (".localhost", ".local", ".internal", ".svc")


def _is_locally_served_endpoint(endpoint: str | None) -> bool:
    """Whether *endpoint* points at a host inside this deployment.

    Deliberately does not resolve DNS: this runs on the indexing event loop for
    every batch, and a lookup here would block it. A name that cannot be judged
    from its text alone is treated as remote, which only costs the shorter
    timeout budget the caller already used before endpoints were consulted.
    """
    if not endpoint:
        return False
    host = urlparse(endpoint if "//" in endpoint else f"//{endpoint}").hostname
    if not host:
        return False
    host = host.lower().removesuffix(".")

    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        pass

    if host == "localhost" or host.endswith(_LOCAL_HOSTNAME_SUFFIXES):
        return True
    # Single-label names only resolve inside a private network — a Docker
    # Compose service name or a Kubernetes short name.
    return "." not in host


_SHOWN_SCHEME = re.compile(r"[a-z][a-z0-9+.\-]*")
_SHOWN_HOST = re.compile(r"[a-z0-9._\-]+|[0-9a-f:.]+")


def _shown(endpoint: object) -> str:
    """*endpoint* as it may appear in an error or log line: the scheme and host only, quoted.

    Never userinfo, port, path, query or fragment. A parser ends the authority at the first
    ``/``, ``?`` or ``#`` in a password or token and would show what is left as the host, so
    the host is shown only when the text after the last ``@``, parsed the same way, names the
    same one. A port that is not a number (a password's second ``:`` part) fails the parse.
    Anything that does not parse that safely is shown as ``<redacted-url>``.
    """
    if not isinstance(endpoint, str):
        return repr(type(endpoint).__name__)
    try:
        parsed = urlsplit(endpoint)
        host = (parsed.hostname or "").lower()
        _ = parsed.port  # a non-numeric port is where the rest of a "user:password" ends up
        if "@" in endpoint:
            after = urlsplit("//" + endpoint.rpartition("@")[2])
            if (after.hostname or "").lower() != host:
                host = ""
            _ = after.port
    except ValueError:
        host = ""
    if not (host and _SHOWN_SCHEME.fullmatch(parsed.scheme) and _SHOWN_HOST.fullmatch(host)):
        return repr("<redacted-url>")
    return repr(f"{parsed.scheme}://[{host}]" if ":" in host else f"{parsed.scheme}://{host}")


_URL_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")


def _endpoint_host(endpoint: object) -> str:
    """The host a client would connect to for *endpoint*, or "" when it names none.

    Raises:
        ValueError: when the value is not text or is not an http(s) URL.
    """
    if not isinstance(endpoint, str):
        raise ValueError(f"Model endpoint must be a URL, got {type(endpoint).__name__}.")
    host: str | None
    try:
        parsed = urlparse(endpoint if _URL_SCHEME.match(endpoint) else f"//{endpoint}")
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("", "http", "https"):
            raise ValueError("not http(s)")
        if not host.isascii():
            # Clients convert the name with IDNA before connecting, which reads "。" and
            # "．" as dots: "169.254．169.254" is dialed as 169.254.169.254.
            host = host.encode("idna").decode("ascii")
    except ValueError:
        # The parser's own error can quote the raw netloc, password included, so it is
        # not kept as the cause or context: raise outside this handler.
        host = None
    if host is None:
        raise ValueError(f"Model endpoint {_shown(endpoint)} must be an http(s) URL.")
    return host.removesuffix(".")


def require_allowed_endpoint(endpoint: str | None) -> None:
    """Refuse a model endpoint this deployment must not call.

    Text only, like ``_is_locally_served_endpoint``: this runs on the indexing event
    loop for every batch, so it must not resolve DNS. It refuses early with a clear reason;
    what a name resolves to is checked when the client connects (``app.utils.model_egress``)
    and when a config is tested before it is saved (``require_public_endpoint``).

    Raises:
        ValueError: with the reason, worded for the admin who entered the endpoint.
    """
    if not endpoint:
        return
    host = _endpoint_host(endpoint)
    if not host:
        return  # nothing a client could connect to; a provider that needs it fails on its own
    ip = literal_ip(host)
    if (ip is not None and is_never_allowed_address(ip)) or host == "metadata.google.internal":
        announce_refused(host if ip is None else ip)
        raise ValueError(
            f"Model endpoint {_shown(endpoint)} is a link-local or cloud metadata address, which is never allowed."
        )
    if (
        private_addresses_blocked()
        and not is_platform_endpoint(endpoint)
        and (_ip_is_blocked(ip) if ip is not None else _is_locally_served_endpoint(f"//{host}"))
    ):
        announce_refused(host if ip is None else ip)
        raise ValueError(
            f"Model endpoint {_shown(endpoint)} is a private or internal address, which this deployment "
            f"does not allow ({PRIVATE_ADDRESS_SWITCH_ENV})."
        )


def _resolved_addresses(host: str) -> list[IPAddress]:
    """Raises ``socket.gaierror`` or ``UnicodeError`` when the name cannot be looked up."""
    return parse_answers(socket.getaddrinfo(host, None, type=socket.SOCK_STREAM))


def _unresolved_reason(endpoint: str, error: Exception | None) -> str:
    if isinstance(error, socket.gaierror) and error.errno == socket.EAI_AGAIN:
        return f"Model endpoint {_shown(endpoint)} could not be checked: temporary DNS failure. Try again."
    return f"Model endpoint {_shown(endpoint)} does not resolve: no address was found for its host name."


async def require_public_endpoint(endpoint: str | None) -> None:
    """``require_allowed_endpoint`` plus a DNS lookup, for testing a config before it is
    saved: a name that does not resolve, or resolves to an address the text check refuses,
    is refused too.

    A name reached through an ``HTTP(S)_PROXY`` may resolve only on the proxy's side, so a
    failed local lookup is not held against it.

    Raises:
        ValueError: with the reason. It does not say what the name resolves to: that would
            tell the caller about addresses inside the deployment's network.
    """
    require_allowed_endpoint(endpoint)
    if not endpoint or is_platform_endpoint(endpoint):
        return
    host = _endpoint_host(endpoint)
    if not host or literal_ip(host) is not None:
        return
    lookup_error: Exception | None = None
    try:
        addresses = await asyncio.to_thread(_resolved_addresses, host)
    except (socket.gaierror, UnicodeError) as e:
        addresses, lookup_error = [], e
    if not addresses:
        if env_proxy_applies(endpoint):
            return
        raise ValueError(_unresolved_reason(endpoint, lookup_error)) from lookup_error
    reason = address_refusal(addresses, allow_private=private_allowed_for(endpoint))
    if reason is not None:
        raise ValueError(f"Model endpoint {_shown(endpoint)} resolves to {reason}.")


def _endpoint_client_kwargs(base_url: str, config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """``AsyncOpenAI`` arguments for a configured endpoint, on a client that checks what the
    name resolves to as it connects and answers a redirect instead of following it, and that
    carries the connection's identity forwarding when it is enabled."""
    from app.services.model_identity.transport.instrument import model_http_client

    require_allowed_endpoint(base_url)
    return {"base_url": base_url, "http_client": model_http_client(base_url, config)}


def _forwarding_configuration(configuration: Mapping[str, Any] | None) -> dict[str, Any]:
    """The identity-forwarding part of a connection's configuration.

    The admin dialog saves flat ``identityForwarding*`` fields and the API may send one
    nested ``identityForwarding`` object; ``settings_from_config`` reads both, so both are kept.
    """
    return {
        key: value
        for key, value in (configuration or {}).items()
        if key == "identityForwarding" or key.startswith("identityForwarding")
    }


def _media_client_kwargs(
    base_url: str | None,
    identity_forwarding: Mapping[str, Any] | None,
    ai_mode_entry: tuple[str, str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """HTTP arguments for an image, TTS or STT client.

    ``identity_forwarding`` is the connection's forwarding configuration (see
    ``_forwarding_configuration``). ``ai_mode_entry`` (model type, provider, model entry) gives the client the AI
    mode's request and dial guards (``app/ai_mode/guard.py``), so a request is refused once the org is in a Private
    mode and is not local, or would go through a proxy. A connection with neither keeps the SDK's own client.
    """
    from app.services.model_identity.transport.instrument import (
        model_http_client,
        settings_from_config,
    )

    config = {"configuration": dict(identity_forwarding or {})}
    if base_url:
        kwargs = _endpoint_client_kwargs(base_url, config)
    elif settings_from_config(config).enabled or ai_mode_entry is not None:
        kwargs = {"http_client": model_http_client("", config)}
    else:
        return {}
    if ai_mode_entry is not None:
        from app.ai_mode.guard import guard_http_client

        guard_http_client(kwargs["http_client"], *ai_mode_entry)
    return kwargs


def _ai_mode_http_client(ai_mode_entry: tuple[str, str, Mapping[str, Any]] | None, timeout: float) -> httpx.AsyncClient:
    """The httpx client for a media adapter that calls its provider's REST API itself, with the AI mode's request and
    dial guards when the factory gave it an entry (as ``_media_client_kwargs`` does for the SDK adapters)."""
    client = httpx.AsyncClient(timeout=timeout)
    if ai_mode_entry is not None:
        from app.ai_mode.guard import guard_http_client

        guard_http_client(client, *ai_mode_entry)
    return client


# Where each kind of model keeps its SDK clients; shared with identity forwarding.
_OPENAI_ROOT_CLIENTS = OPENAI_ROOT_CLIENTS
_OPENAI_RESOURCE_CLIENTS = OPENAI_RESOURCE_CLIENTS
_OWN_CLIENTS = OWN_CLIENTS


def _guard_clients(model: _SdkModel, sdk_clients: tuple[str, ...], endpoint: str | None) -> _SdkModel:
    """Guard a model's HTTP clients with ``guard_httpx_client``: no redirects (the OpenAI,
    Anthropic and Ollama SDKs follow them by default), and every new connection dials only
    an address that passed the endpoint policy."""
    for sdk_client in sdk_clients:
        guard_httpx_client(attrgetter(sdk_client)(model)._client, endpoint)
    return model


def is_local_cpu_embedding_provider(
    provider: str | None, endpoint: str | None = None, rate_limit: "RateLimits | None" = None, *, on_gpu: bool = False
) -> bool:
    """Whether *provider* embeds on hardware this deployment shares.

    Callers use this to pick batch size, concurrency and timeout budgets, so
    the question is "is this as slow as a CPU model next door", not "is the
    vendor named locally". A self-hostable provider pointed at a private
    address answers yes; the same provider pointed at a vendor's cloud does not.

    ``None`` counts as local: an unconfigured deployment falls back to
    ``get_default_embedding_model()``.

    A ``rate_limit`` (the model's configured limits) means the admin treats the endpoint as a
    rate-limited provider, so a self-hostable provider with one is not local whatever its address.
    ``on_gpu`` (``served_on_gpu``) is the admin saying the server is a fast one, with the same effect.
    """
    if provider is None or provider in LOCAL_CPU_EMBEDDING_PROVIDERS:
        return True
    if rate_limit is not None or on_gpu:
        return False
    return (
        provider in SELF_HOSTABLE_EMBEDDING_PROVIDERS
        and _is_locally_served_endpoint(endpoint)
    )


class LLMProvider(Enum):
    ANTHROPIC = "anthropic"
    ATLASCLOUD = "atlascloud"
    AWS_BEDROCK = "bedrock"
    AZURE_AI = "azureAI"
    AZURE_OPENAI = "azureOpenAI"
    COHERE = "cohere"
    FIREWORKS = "fireworks"
    GEMINI = "gemini"
    GROQ = "groq"
    LITELLM_PROXY = "litellmProxy"
    LM_STUDIO = "lmStudio"
    MINIMAX = "minimax"
    MISTRAL = "mistral"
    OLLAMA = "ollama"
    OPENAI = "openAI"
    OPENAI_COMPATIBLE = "openAICompatible"
    OPENROUTER = "openRouter"
    TOGETHER = "together"
    VERTEX_AI = "vertexAI"
    XAI = "xai"


class ImageGenerationProvider(Enum):
    LITELLM_PROXY = "litellmProxy"
    OPENAI = "openAI"
    OPENAI_COMPATIBLE = "openAICompatible"
    GEMINI = "gemini"
    OPENROUTER = "openRouter"


class TTSProvider(Enum):
    LITELLM_PROXY = "litellmProxy"
    OPENAI = "openAI"
    OPENAI_COMPATIBLE = "openAICompatible"
    GEMINI = "gemini"
    OPENROUTER = "openRouter"


class STTProvider(Enum):
    LITELLM_PROXY = "litellmProxy"
    OPENAI = "openAI"
    OPENAI_COMPATIBLE = "openAICompatible"
    WHISPER = "whisper"
    WISPR = "wispr"
    GEMINI = "gemini"
    OPENROUTER = "openRouter"

MAX_OUTPUT_TOKENS = 4096
# Every chat model's client timeout (per read: a stream that trickles never trips it). Test rigs that call
# live models build their clients with it too, so a stalled connection fails there as it does here (P4.9).
DEFAULT_LLM_TIMEOUT_S = 360.0
MAX_OUTPUT_TOKENS_CLAUDE_MODERN = 16384
MAX_OUTPUT_TOKENS_CLAUDE_4_5 = 64000

def embedding_config_hash(embedding_configs: "list[dict[str, Any]] | None") -> str:
    """Deterministic hash of the embedding config, for cache invalidation.

    Covers every field that changes which client gets built or how it
    authenticates, so a change made in the admin UI rebuilds the model rather
    than being served from a stale cache. Shared by the indexing and retrieval
    paths so both invalidate on the same events.
    """
    if not embedding_configs:
        return "default"
    from app.services.model_identity.transport.instrument import settings_from_config

    serialisable = []
    for cfg in embedding_configs:
        configuration = cfg.get("configuration") or {}
        entry = {
            "provider": cfg.get("provider"),
            "isDefault": cfg.get("isDefault"),
            "isMultimodal": cfg.get("isMultimodal"),
            "model": configuration.get("model"),
            "endpoint": configuration.get("endpoint"),
            "dimensions": configuration.get("dimensions"),
            "apiKey": configuration.get("apiKey"),
            "organizationId": configuration.get("organizationId"),
            "trustRemoteCode": configuration.get("trustRemoteCode"),
            "region": configuration.get("region"),
            "awsAccessKeyId": configuration.get("awsAccessKeyId"),
            "awsAccessSecretKey": configuration.get("awsAccessSecretKey"),
            "serviceAccountJson": configuration.get("serviceAccountJson"),
            "project": configuration.get("project"),
            "location": configuration.get("location"),
            "identityForwarding": settings_from_config({"configuration": configuration}).fingerprint,
        }
        # Added only when saved, so an entry without it hashes as before.
        if configuration.get(AUTH_METHOD_FIELD):
            entry[AUTH_METHOD_FIELD] = configuration[AUTH_METHOD_FIELD]
        # Which guards the client carries and whether the image provider may be built in a Private mode. Added only
        # when declared, so an entry without it hashes as before and an install does not see its config as changed.
        if cfg.get("locality") is not None:
            entry["locality"] = cfg["locality"]
        serialisable.append(entry)
    return hashlib.sha256(
        json.dumps(serialisable, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]


def embedding_client_key(embedding_configs: "list[dict[str, Any]] | None") -> str:
    """The cache key of a built embedding client: ``embedding_config_hash`` plus whether the selected entry has a rate limit
    and whether its server is marked as one with a GPU.

    Either decides whether the client is wrapped to charge a bucket and whether a private endpoint counts as
    local, so a client cached before one was set must be built again. The limit's value is not part of the key (it is
    applied to the registry without a rebuild), and an entry with neither keeps the plain hash it always had.
    """
    key = embedding_config_hash(embedding_configs)
    if not embedding_configs:
        return key
    entry = next((c for c in embedding_configs if c.get("isDefault", False)), embedding_configs[0])
    configuration = entry.get("configuration")
    if rate_limit_of(configuration) is not None:
        key += ":limited"
    return f"{key}:gpu" if served_on_gpu(configuration) else key


# The provider's own per-minute limits for an embedding model, from
# ``configuration.rateLimit``: ``{"requestsPerMinute": int, "tokensPerMinute": int}``,
# either one null or left out. The admin API validates the same shape (whole numbers from
# 1 to 10**9, no other keys); this reader holds to it again because the stored value is
# also whatever an older, looser API let through.
RATE_LIMIT_MAX = 10**9
_RATE_LIMIT_KEYS = {"requestsPerMinute": "rpm", "tokensPerMinute": "tpm"}


@dataclass(frozen=True)
class RateLimits:
    """The provider's limits on one dimension each; ``None`` means no limit of that kind."""

    rpm: int | None
    tpm: int | None


def _rate_limit_number(value: object) -> int:
    """A whole number from 1 to ``RATE_LIMIT_MAX``, or ``ValueError``. A float counts when it is
    finite and integral (JSON has one number type, so ``3000.0`` is 3000); a bool never does."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("not a number")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError("not a whole number")
        value = int(value)
    if not 1 <= value <= RATE_LIMIT_MAX:
        raise ValueError("out of range")
    return value


def served_on_gpu(configuration: object) -> bool:
    """Whether the admin marked the model's own server as one with a GPU."""
    return isinstance(configuration, Mapping) and configuration.get("servedOnGpu") is True


def rate_limit_of(configuration: object) -> RateLimits | None:
    """The limits stored on a model's ``configuration``, or ``None`` for no limit.

    Absent, ``None``, ``{}`` and every key null all mean no limit. A value that is not an object,
    or a key that is not a whole number in range, makes the whole value ``None`` with one warning
    (never "unlimited at a guessed number", and never an exception). An unknown key is ignored,
    with a warning, so a short ``rpm`` / ``tpm`` typo reads as no limit rather than as a limit.
    The warning names the key, never the value.
    """
    if not isinstance(configuration, Mapping):
        return None
    raw = configuration.get("rateLimit")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        logger.warning("Ignoring configuration.rateLimit: it is not an object")
        return None
    unknown = sorted(str(key) for key in raw if key not in _RATE_LIMIT_KEYS)
    if unknown:
        logger.warning(
            "Ignoring unknown configuration.rateLimit key(s): %s", ", ".join(unknown)
        )
    parsed: dict[str, int | None] = {}
    for key, name in _RATE_LIMIT_KEYS.items():
        value = raw.get(key)
        if value is None:
            parsed[name] = None
            continue
        try:
            parsed[name] = _rate_limit_number(value)
        except ValueError as error:
            logger.warning("Ignoring configuration.rateLimit: %s is %s", key, error_text(error))
            return None
    if parsed["rpm"] is None and parsed["tpm"] is None:
        return None
    return RateLimits(rpm=parsed["rpm"], tpm=parsed["tpm"])


def get_default_embedding_model() -> Embeddings:
    model = fallback_embedding_model()
    embeddings = get_embedding_server_embeddings(model)
    return _decorate_embeddings(embeddings, "default", model, {"configuration": {"model": model}})

logger = create_logger("aimodels")

# botocore's defaults are 60s connect, 60s read and legacy retries (up to 5
# attempts), so a wrong region, a model not enabled in it, or an endpoint that
# does not resolve becomes ~300s of silent retrying. Nothing upstream can tell
# that apart from a slow model, so the health check reports a timeout and the
# admin learns nothing.
#
# A connection that cannot be made fails fast; a request that reached Bedrock
# is given room, because extended thinking legitimately takes a while.
_BEDROCK_CONNECT_TIMEOUT_S = 10
_BEDROCK_READ_TIMEOUT_S = 120
_BEDROCK_MAX_ATTEMPTS = 2


def _bedrock_client_config(sdk_retries: int | None = None) -> "BotocoreConfig":
    """botocore's config for a Bedrock client. ``sdk_retries`` (not None) fixes the retries botocore makes on its own,
    over the ``PIPESHUB_BEDROCK_MAX_ATTEMPTS`` default (``total_max_attempts`` counts the first request)."""
    from botocore.config import Config

    return Config(
        connect_timeout=env_int(
            "PIPESHUB_BEDROCK_CONNECT_TIMEOUT", _BEDROCK_CONNECT_TIMEOUT_S, lo=1, hi=120,
        ),
        read_timeout=env_int(
            "PIPESHUB_BEDROCK_READ_TIMEOUT", _BEDROCK_READ_TIMEOUT_S, lo=5, hi=900,
        ),
        retries=(
            {"mode": "standard", "total_max_attempts": sdk_retries + 1}
            if sdk_retries is not None
            else {
                "mode": "standard",
                "max_attempts": env_int("PIPESHUB_BEDROCK_MAX_ATTEMPTS", _BEDROCK_MAX_ATTEMPTS, lo=1, hi=5),
            }
        ),
    )


_BEDROCK_KEYS_REQUIRED = "Enter an AWS access key and secret for this model."


class CredentialsRequiredError(ValueError):
    """The admin has to enter credentials; the message is safe to show them."""


class ModelSettingsError(ValueError):
    """A model's settings are missing a field or hold one that is not valid; the message is safe to show the admin."""


def _is_throttle(exc: BaseException) -> bool:
    """Whether a provider error is a throttle (429), as the embedding gateway reads one."""
    from app.services.llm_gateway.embedding_gateway import EmbeddingGateway
    from app.services.spend_guard.retry_policy import RetryKind

    return EmbeddingGateway.retry_kind(exc) is RetryKind.THROTTLE


def _bedrock_embeddings_class() -> type:
    """``BedrockEmbeddings`` that embeds Cohere documents as ``search_document``.

    The library's ``aembed_documents`` sends every text through ``embed_query``, which asks Cohere
    for ``search_query`` vectors. Here a Cohere model sends each text with the document input type
    and still sends one request per text, all at once, as the library does. Queries and every other
    model keep the library's own path."""
    from langchain_aws import BedrockEmbeddings
    from langchain_core.runnables.config import run_in_executor

    class _DocumentTypedBedrockEmbeddings(BedrockEmbeddings):
        def _embed_document(self, text: str) -> list[float]:
            embedding = self._embedding_func(text, input_type="search_document")
            return self._normalize_vector(embedding) if self.normalize else embedding

        async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
            if self._inferred_provider != "cohere":
                return await super().aembed_documents(texts)
            # Every send finishes before an error is raised, so no request is still in flight when the attempt ends.
            # A caller's timeout cannot stop a send already in its thread; it can only stop waiting for it.
            sends = [spawn_in_request(run_in_executor(None, self._embed_document, text)) for text in texts]
            try:
                results = await asyncio.gather(*sends, return_exceptions=True)
            except asyncio.CancelledError as cancelled:
                # The caller's timeout would otherwise hide a send that already failed: a 429 must still pause the
                # consumer, so the failure rides on the cancellation the timeout is raised from. A throttle is the one
                # to carry when a send of another kind failed too: the pause reads only the chain it is handed.
                failures = [s.exception() for s in sends if s.done() and not s.cancelled() and s.exception()]
                if failures and cancelled.__cause__ is None:
                    cancelled.__cause__ = next((f for f in failures if _is_throttle(f)), failures[0])
                raise
            failures = [r for r in results if isinstance(r, BaseException)]
            if failures:
                # A throttle is the failure the caller sees when any send was throttled: the consumer's pause reads only
                # the error it is handed, and a 500 listed before the 429 would otherwise hide it.
                raise next((f for f in failures if _is_throttle(f)), failures[0])
            return list(results)

    # Keeps the library's class name, which tools that inspect a model's SDK settings key on.
    _DocumentTypedBedrockEmbeddings.__name__ = _DocumentTypedBedrockEmbeddings.__qualname__ = "BedrockEmbeddings"
    return _DocumentTypedBedrockEmbeddings


def bedrock_region(configuration: Mapping[str, Any]) -> str | None:
    """The region a Bedrock client is built for: the model's own, else the one this server's AWS setup names
    (``AWS_DEFAULT_REGION`` or the AWS config file). None when neither names one.

    A blank region must not reach boto3: it builds ``https://bedrock-runtime..amazonaws.com`` from it.
    """
    region = str(configuration.get("region") or "").strip()
    if region:
        return region
    import botocore.session

    return str(botocore.session.get_session().get_config_variable("region") or "").strip() or None


def configured_region(provider: str | None, configuration: Mapping[str, Any] | None) -> str | None:
    """The region a model of *provider* is built for: Bedrock's as ``bedrock_region`` resolves it, any other
    provider's saved region with blanks treated as none."""
    if not configuration:
        return None
    if provider == EmbeddingProvider.AWS_BEDROCK.value:
        return bedrock_region(configuration)
    return str(configuration.get("region") or "").strip() or None


def _create_bedrock_client(
    configuration: Mapping[str, Any], *, allow_ambient: bool, service_name: str = "bedrock-runtime",
    sdk_retries: int | None = None,
) -> BaseClient:
    """Create a boto3 Bedrock client with proper credential handling.

    Explicit keys from the configuration (awsAccessKeyId / awsAccessSecretKey)
    are used when both are set. Otherwise, including when only one is set, the
    boto3 default credential chain (env vars, ~/.aws, EC2 IAM role, ECS task role)
    is used when the caller passes ``allow_ambient``; without it the model is refused.

    ``endpoint_url`` (optional) sends the ``bedrock-runtime`` client to a private endpoint instead of the regional one;
    it must pass ``require_allowed_endpoint``, and every connection to it dials only an address that passes
    ``model_egress`` (``guard_botocore_client``).
    """
    import boto3

    region = bedrock_region(configuration)
    # Optional: a private endpoint for the runtime service (for example an interface VPC endpoint). Empty keeps the regional endpoint.
    # The control-plane client keeps its own endpoint: it is a different service with its own address.
    endpoint_url = (configuration.get("endpoint_url") or "").strip() if service_name == "bedrock-runtime" else ""
    if endpoint_url:
        require_allowed_endpoint(endpoint_url)
    aws_access_key = (configuration.get("awsAccessKeyId") or "").strip()
    aws_secret_key = (configuration.get("awsAccessSecretKey") or "").strip()

    if aws_access_key and aws_secret_key:
        logger.info("Creating Bedrock client with explicit AWS credentials")
        session = boto3.Session(
            aws_access_key_id=aws_access_key,
            aws_secret_access_key=aws_secret_key,
            region_name=region,
        )
    else:
        if not allow_ambient:
            raise CredentialsRequiredError(_BEDROCK_KEYS_REQUIRED)
        if aws_access_key or aws_secret_key:
            logger.warning("Only one of the AWS access key and secret is set for this Bedrock model.")
        logger.info(
            "No explicit AWS credentials provided for Bedrock; "
            "using default credential chain (env vars AWS_ACCESS_KEY_ID / "
            "AWS_SECRET_ACCESS_KEY, ~/.aws/credentials, EC2 IAM role, ECS task role)"
        )
        session = boto3.Session(region_name=region)

    if not endpoint_url:
        return session.client(service_name, config=_bedrock_client_config(sdk_retries))
    client = session.client(service_name, config=_bedrock_client_config(sdk_retries), endpoint_url=endpoint_url)
    guard_botocore_client(client, endpoint_url)
    return client


_EMBEDDING_MODEL_NAME_MISSING = "Enter the embedding model's name, then try again."
_VERTEX_KEY_FILE_INVALID = (
    "The Vertex AI service account JSON isn't a valid service account key. "
    "Upload the JSON key file downloaded from Google Cloud, then try again."
)


def _create_vertex_credentials(service_account_json: str) -> Any:
    """Build GCP credentials from a service-account JSON string (from UI config).

    Credentials are never read from environment variables; callers must pass
    the JSON key material stored in the model configuration.
    """
    import json

    from google.oauth2 import service_account

    try:
        info = json.loads(service_account_json)
    except ValueError as e:
        raise ModelSettingsError(_VERTEX_KEY_FILE_INVALID) from e
    # A key file is a JSON object; `null`, a list or a string would fail inside google-auth with an AttributeError.
    if not isinstance(info, dict):
        raise ModelSettingsError(_VERTEX_KEY_FILE_INVALID)
    # google-auth sends the signed token request to the key file's own token_uri.
    require_allowed_endpoint(info.get("token_uri"))
    try:
        return service_account.Credentials.from_service_account_info(
            info,
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
    except (ValueError, KeyError, TypeError) as e:
        # google-auth's own text quotes the missing field names; the admin only needs to know the file is not a key.
        raise ModelSettingsError(_VERTEX_KEY_FILE_INVALID) from e


def _vertex_credentials(configuration: Mapping[str, Any]) -> Any:  # noqa: ANN401
    """The credentials a Vertex AI model signs in with: its saved service account key, or, only when the model is set
    to, this server's application default credentials (``vetted_model_configuration`` has checked it may)."""
    keyless = uses_server_identity(LLMProvider.VERTEX_AI.value, configuration)
    sa_json = configuration.get("serviceAccountJson")
    if not keyless and not sa_json:
        raise ModelSettingsError(
            "Vertex AI requires a service account JSON. "
            "Please upload a valid service account JSON key file."
        )
    if not configuration.get("project"):
        raise ModelSettingsError(
            "Vertex AI requires a GCP Project ID. "
            "Please provide the Google Cloud project that hosts Vertex AI."
        )
    return google_application_default_credentials() if keyless else _create_vertex_credentials(sa_json)


def _azure_openai_auth_kwargs(configuration: Mapping[str, Any]) -> dict[str, Any]:
    """How the Azure OpenAI SDK signs in: the saved API key, or this server's Entra identity when the model says so."""
    if not uses_server_identity(LLMProvider.AZURE_OPENAI.value, configuration):
        return {"api_key": configuration["apiKey"]}
    endpoint = configuration.get("endpoint")
    return {
        "azure_ad_token_provider": azure_token_provider(endpoint),
        "azure_ad_async_token_provider": azure_async_token_provider(endpoint),
    }


def _send_only_own_azure_credentials(model: _SdkModel, sdk_clients: tuple[str, ...], api_key: str) -> _SdkModel:
    """Keep this server's Azure OpenAI environment variables out of a model's requests. ``api_key``: "" when keyless."""
    from harness_core.models.transports.azure_openai import only_own_credentials

    for sdk_client in sdk_clients:
        only_own_credentials(attrgetter(sdk_client)(model), api_key)
    return model


_VERTEX_LOCATION = re.compile(r"[a-z0-9-]+")


def _vertex_location(configuration: dict[str, Any]) -> str:
    """The configured Vertex AI region. The SDK puts it in the API host name, so anything
    but a region name would point the client at another host.

    Raises:
        ValueError: when the value is not a region name.
    """
    location = configuration.get("location") or "us-central1"
    if not isinstance(location, str) or not _VERTEX_LOCATION.fullmatch(location):
        raise ValueError(f"Vertex AI location {location!r} must be a region name such as 'us-central1'.")
    return location


def is_multimodal_llm(config: dict[str, Any]) -> bool:
    """
    Check if an LLM configuration supports multimodal capabilities.

    Args:
        config: LLM configuration dictionary

    Returns:
        bool: True if the LLM supports multimodal capabilities
    """
    return (
        config.get("isMultimodal", False) or
        config.get("configuration", {}).get("isMultimodal", False)
    )


def _set_embedding_dimensions_kwarg(
    kwargs: Dict[str, Any],
    dimensions: int | None,
    *,
    key: str = "dimensions",
) -> None:
    if dimensions is not None:
        kwargs[key] = dimensions


def _set_openai_client_limits_kwargs(
    kwargs: Dict[str, Any],
    provider: str | None = None,
    endpoint: str | None = None,
    rate_limit: "RateLimits | None" = None,
    *,
    on_gpu: bool = False,
) -> None:
    """Bound one HTTP attempt and disable the SDK's own retry loop.

    Callers wrap embed calls in their own timeout (the indexing pipeline bounds
    each batch), and the SDK's silent 2 retries at a 600s default timeout sit
    entirely inside that budget — so a rate-limited or stalled provider expires
    the caller's clock instead of surfacing as the 429 or timeout it was.
    Retries belong to the caller, which can also signal backpressure; see
    ``app.utils.embedding_retry``.

    Locally served models (LM Studio, self-hosted LiteLLM, etc.) are much
    slower per request than hosted APIs, so they get the same generous timeout
    the local embedding server uses.
    """
    if is_local_cpu_embedding_provider(provider, endpoint, rate_limit, on_gpu=on_gpu):
        kwargs["timeout"] = EMBEDDING_SERVER_REQUEST_TIMEOUT_SECONDS
    else:
        kwargs["timeout"] = REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS
    kwargs["max_retries"] = 0


# `check_embedding_ctx_length=True` makes langchain-openai tiktoken-encode each
# text and send `input` as arrays of token IDs. Only OpenAI's own embeddings
# endpoint accepts that shape; every other server speaking the OpenAI protocol
# (routers such as OpenRouter/Requesty, and providers proxied behind them —
# Google, Cohere, Voyage, Nvidia, ...) requires plain strings and rejects token
# arrays with a 400. tiktoken's vocabulary is OpenAI-specific anyway, so the
# token IDs would be meaningless to a non-OpenAI model even where accepted.
def _accepts_token_array_embedding_input(base_url: str | None) -> bool:
    return is_openai_api_url(base_url)


def select_model_name(
    configuration: Mapping[str, Any],
    model_name: str | None,
    *,
    is_default: bool | None = None,
    empty_error: str = "No model configured",
) -> str:
    """Pick the model a factory should build.

    A default entry may be asked for a name that is not in its stored list
    (callers substitute the active model). A non-default entry must name a
    model it actually stores.
    """
    names = iter_model_names(configuration)
    if model_name is None:
        if not names:
            raise ValueError(empty_error)
        return names[0]
    if not is_default and model_name not in names:
        raise ValueError(
            f"Model name {model_name} not found in {configuration.get('model')}"
        )
    return model_name


# Providers whose servers take no key. A blank key becomes a placeholder because
# the OpenAI-style SDKs fall back to OPENAI_API_KEY from the environment when
# given None, and the Google SDKs do so for a blank string too.
KEYLESS_PROVIDERS = frozenset({"ollama", "lmStudio", "openAICompatible", "litellmProxy"})
# Providers that authenticate some other way (cloud credentials) or run locally.
NON_KEY_PROVIDERS = frozenset(
    {"bedrock", "vertexAI", "default", "sentenceTransformers", "huggingFace", "whisper"}
)
_KEYLESS_PLACEHOLDER = "not-needed"
# Multimodal providers whose SDKs read a key from the environment on a blank key.
AMBIENT_MULTIMODAL_PROVIDERS = frozenset({"gemini", "cohere", "bedrock"})


def _ambient_cloud_credentials_allowed(model_config: Mapping[str, Any]) -> bool:
    # Imported here: edition_services pulls in connector and graph code that
    # every service using this module should not have to load.
    from app.edition_services import ambient_cloud_credentials_allowed

    return ambient_cloud_credentials_allowed(model_config)


# Providers whose SDK, given a blank key, reads a key from this server's environment
# (OPENAI_API_KEY, AZURE_OPENAI_API_KEY, ANTHROPIC_API_KEY, FIREWORKS_API_KEY,
# TOGETHER_API_KEY, OLLAMA_API_KEY) and sends it to the model's configured endpoint,
# with the hosts that key belongs to. No hosts: the endpoint is whatever the admin
# typed (an Azure resource), so it is never the key's own.
# Fireworks' own host: the server-key allowlist below and the rule that reduces a stored embeddings endpoint on it to the stock base use this one name.
FIREWORKS_HOST = "api.fireworks.ai"
_SERVER_KEY_HOSTS: dict[str, tuple[str, ...]] = {
    "openAI": ("api.openai.com",),
    # Gateways read OPENAI_API_KEY too, so only OpenAI's own host may get it.
    "openAICompatible": ("api.openai.com",),
    "litellmProxy": ("api.openai.com",),
    "fireworks": (FIREWORKS_HOST,),
    "together": ("api.together.xyz", "api.together.ai"),
    "ollama": ("ollama.com",),
    "azureOpenAI": (),
    "azureAI": (),
}


# Providers built on the OpenAI SDK with a fixed base URL of their own: a blank key makes
# the SDK send OPENAI_API_KEY to that host, which never owns it.
_FIXED_FOREIGN_HOST_PROVIDERS = frozenset({"openRouter", "minimax"})


def _server_key_would_leave(provider: str, configuration: Mapping[str, Any]) -> bool:
    """True when a blank key would send this server's key to a host that is not the provider's own.

    A blank endpoint is the SDK's default host or the one this server's environment
    names. Otherwise only https on the provider's host or a subdomain of it (OpenAI's
    regional hosts) is its own; the trailing-dot form counts, and an endpoint that does
    not parse does not.
    """
    if provider in _FIXED_FOREIGN_HOST_PROVIDERS:
        return True
    hosts = _SERVER_KEY_HOSTS.get(provider)
    endpoint = str(configuration.get("endpoint") or "").strip()
    if hosts is None or not endpoint:
        return False
    try:
        parsed = urlparse(endpoint)
        host = (parsed.hostname or "").lower().removesuffix(".")
    except ValueError:
        return True
    return parsed.scheme.lower() != "https" or not any(host == h or host.endswith(f".{h}") for h in hosts)


def vetted_model_configuration(
    provider: str, configuration: Mapping[str, Any], model_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a copy of ``configuration`` whose ``apiKey`` is safe to hand to an SDK.

    ``model_config`` is the model entry the edition decides on. When server
    credentials are allowed for it a blank key passes through unchanged, so the
    SDK reads its own environment fallback, but only toward the provider's own
    host: an endpoint anywhere else never gets the server's key, whatever the
    policy. Otherwise, as when no entry is given, key-based providers with a
    blank key are refused and keyless ones get a placeholder. Providers with no
    key field pass unchanged.
    """
    result = dict(configuration)
    if uses_server_identity(provider, result):
        if model_config is None or not _ambient_cloud_credentials_allowed(model_config):
            raise CredentialsRequiredError("This model cannot use the server's identity. Save a key for it.")
        # A key left over from before the change is dropped, so nothing can fall back to it.
        result.pop("apiKey", None)
        result.pop("serviceAccountJson", None)
        return result
    if provider in NON_KEY_PROVIDERS:
        return result
    key = result.get("apiKey")
    if isinstance(key, str) and key.strip():
        return result
    leaves = _server_key_would_leave(provider, result)
    if not leaves and model_config is not None and _ambient_cloud_credentials_allowed(model_config):
        return result
    # ``openAI`` pointed at another host gets the placeholder too: that endpoint may need no key.
    if provider in KEYLESS_PROVIDERS or (provider == "openAI" and leaves):
        result["apiKey"] = _KEYLESS_PLACEHOLDER
        return result
    raise CredentialsRequiredError("Save an API key for this model.")


def _ollama_client_kwargs(configuration: Mapping[str, Any]) -> dict[str, Any]:
    # The Ollama SDK adds OLLAMA_API_KEY from the environment unless an authorization
    # header is set; a key is blank here only when the server's own is allowed for its host.
    if not configuration.get("apiKey"):
        return {}
    return {"headers": {"Authorization": f"Bearer {configuration['apiKey']}"}}


def openai_async_client_kwargs(configuration: Mapping[str, Any]) -> dict[str, Any]:
    """``AsyncOpenAI`` kwargs, including a guarded client when a base URL is set."""
    kwargs: dict[str, Any] = {}
    api_key = configuration.get("apiKey")
    if api_key:
        kwargs["api_key"] = api_key
    organization = configuration.get("organizationId")
    if organization:
        kwargs["organization"] = organization
    endpoint = configuration.get("endpoint") or None
    if isinstance(endpoint, str):
        endpoint = endpoint.strip() or None
    if endpoint:
        kwargs.update(_endpoint_client_kwargs(endpoint, {"configuration": configuration}))
    return kwargs


FIREWORKS_BASE_URL = f"https://{FIREWORKS_HOST}/inference/v1"


def _parse_http_url(value: str) -> ParseResult | None:
    """``value`` parsed, or None when it is not an http(s) URL the HTTP client would accept: no scheme or host, an unclosed bracket, a
    non-numeric port, a control character. The port and the HTTP client's own parse are read here because ``urlparse`` checks neither."""
    try:
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
            return None
        parsed.port  # noqa: B018 - reading it is the check: a bad port raises ValueError here
        httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        return None
    return parsed


def _fireworks_base_url(endpoint: object) -> str:
    """The base URL a Fireworks embeddings client dials, from the stored ``endpoint``.

    Before the endpoint was honoured the stored value was ignored, so installs hold values nobody validated. None of
    them may stop working on upgrade: a blank, non-text or unusable value (no scheme or host, a bad port or bracket, a control character) falls back to the stock base URL (with a
    warning for the scheme-less one, which is a mistake the admin should fix), and a value on Fireworks' own host
    (any path, a trailing dot, a trailing ``/embeddings``, a trailing slash) is reduced to the ``/inference/v1`` base. A value on
    another host is used as given, minus a trailing ``/embeddings``.
    """
    if not isinstance(endpoint, str) or not endpoint.strip():
        return FIREWORKS_BASE_URL
    value = endpoint.strip().rstrip("/")
    parsed = _parse_http_url(value)
    if parsed is None:
        logger.warning(
            "The stored Fireworks embedding endpoint is not an http(s) URL the client can use; using %s. Set it to a full URL such as %s",
            FIREWORKS_BASE_URL, FIREWORKS_BASE_URL,  # the stored value is not logged: it may carry credentials
        )
        return FIREWORKS_BASE_URL
    if value.endswith("/embeddings"):
        value = value[: -len("/embeddings")].rstrip("/")
        parsed = _parse_http_url(value) or parsed
    if (parsed.hostname or "").lower().rstrip(".") == FIREWORKS_HOST:
        return FIREWORKS_BASE_URL      # whatever the path: the client appends /embeddings to the one base Fireworks serves
    return value


def get_embedding_model(
    provider: str, config: dict[str, Any], model_name: str | None = None, sdk_retries: int | None = None,
) -> Embeddings:
    """Build the embeddings client of a configured provider. ``sdk_retries`` is how many times its SDK repeats a failed
    request on its own (``None``: the SDK's default). Providers whose clients are already built without retries
    (every OpenAI-protocol one, Fireworks and Together included, see ``_set_openai_client_limits_kwargs``) keep that whatever the value."""
    embeddings = _get_embedding_model_impl(provider, config, model_name, sdk_retries)
    return _decorate_embeddings(embeddings, provider, model_name, config)


def _get_embedding_model_impl(
    provider: str, config: dict[str, Any], model_name: str | None = None, sdk_retries: int | None = None,
) -> Embeddings:
    configuration = config['configuration']
    # Fireworks ignored its stored endpoint until it was honoured, so a value nobody validated (blank, not text, not http(s)) falls back
    # to the stock URL: it is normalized first and the destination it resolves to is the one checked, metadata addresses included.
    fireworks_endpoint = (
        _fireworks_base_url(configuration.get("endpoint")) if provider == EmbeddingProvider.FIREWORKS.value else None
    )
    require_allowed_endpoint(fireworks_endpoint or configuration.get("endpoint"))
    is_default = config.get("isDefault")
    if model_name is None and not iter_model_names(configuration):
        # A saved or submitted config with no model name is the admin's to fix; the no-config default is
        # `get_default_embedding_model`, which never comes here.
        raise ModelSettingsError(_EMBEDDING_MODEL_NAME_MISSING)
    model_name = select_model_name(
        configuration,
        model_name,
        is_default=is_default,
        empty_error="No embedding model configured",
    )
    configuration = vetted_model_configuration(provider, configuration, config)

    logger.debug(f"Getting embedding model: provider={provider}, model_name={model_name}")

    raw_dims = configuration.get("dimensions")
    dimensions: int | None = None
    if raw_dims not in (None, "", 0):
        try:
            dimensions = int(raw_dims)
        except (ValueError, TypeError):
            logger.warning(f"Non-numeric dimensions value ignored: {raw_dims!r}")

    if provider == EmbeddingProvider.AZURE_AI.value:
        from langchain_openai.embeddings import OpenAIEmbeddings
        if model_name and ("cohere" in model_name.lower() or "embed-v" in model_name.lower()):
            check_embedding_ctx_length = False
        else:
            check_embedding_ctx_length = True
        kwargs: Dict[str, Any] = dict(
            model=model_name,
            api_key=configuration['apiKey'],
            base_url=configuration['endpoint'],
            check_embedding_ctx_length=check_embedding_ctx_length,
        )
        _set_embedding_dimensions_kwarg(kwargs, dimensions)
        _set_openai_client_limits_kwargs(kwargs, provider, configuration.get('endpoint'))
        return _guard_clients(OpenAIEmbeddings(**kwargs), _OPENAI_RESOURCE_CLIENTS, configuration.get("endpoint"))

    elif provider == EmbeddingProvider.AZURE_OPENAI.value:
        from langchain_openai.embeddings import AzureOpenAIEmbeddings

        kwargs = dict(
            model=model_name,
            **_azure_openai_auth_kwargs(configuration),
            api_version=AZURE_EMBEDDING_API_VERSION,
            azure_endpoint=configuration['endpoint'],
        )
        deployment_name = configuration.get("deploymentName")
        if deployment_name:
            kwargs["azure_deployment"] = deployment_name
        _set_embedding_dimensions_kwarg(kwargs, dimensions)
        _set_openai_client_limits_kwargs(kwargs, provider, configuration.get('endpoint'))
        model = _send_only_own_azure_credentials(
            AzureOpenAIEmbeddings(**kwargs), _OPENAI_RESOURCE_CLIENTS, kwargs.get("api_key", ""),
        )
        return _guard_clients(model, _OPENAI_RESOURCE_CLIENTS, configuration.get("endpoint"))

    elif provider == EmbeddingProvider.COHERE.value:
        from langchain_cohere import CohereEmbeddings

        cohere_kwargs: dict[str, Any] = {"model": model_name, "cohere_api_key": configuration['apiKey']}
        if sdk_retries is not None:
            cohere_kwargs["max_retries"] = sdk_retries + 1  # its tenacity layer counts attempts
        return _limit_cohere_retries(CohereEmbeddings(**cohere_kwargs), sdk_retries)


    elif provider == EmbeddingProvider.DEFAULT.value:
        # The model the entry was saved with (the built-in service's offer at the time); raw client:
        # get_embedding_model() decorates the result once.
        return get_embedding_server_embeddings(model_name)

    elif provider == EmbeddingProvider.FIREWORKS.value:
        from langchain_fireworks import FireworksEmbeddings
        fireworks_embeddings = FireworksEmbeddings(
            model=model_name,
            api_key=configuration['apiKey'],
            base_url=fireworks_endpoint,
        )
        # Same limits as every OpenAI-protocol embeddings client; the SDK client reads both on every request.
        limits: dict[str, Any] = {}
        _set_openai_client_limits_kwargs(limits, provider, fireworks_endpoint)
        # FireworksEmbeddings builds its client against api.fireworks.ai and drops the base_url it is given.
        fireworks_embeddings.client.base_url = fireworks_endpoint
        fireworks_embeddings.client.timeout = limits["timeout"]
        fireworks_embeddings.client.max_retries = limits["max_retries"]
        return _guard_clients(fireworks_embeddings, ("client",), fireworks_endpoint)

    elif provider == EmbeddingProvider.GEMINI.value:
        from langchain_google_genai import GoogleGenerativeAIEmbeddings

        if not model_name.startswith("models/"):
            model_name = f"models/{model_name}"
        gemini_kwargs: Dict[str, Any] = dict(
            model=model_name,
            google_api_key=configuration['apiKey'],
        )
        _set_embedding_dimensions_kwarg(
            gemini_kwargs, dimensions, key="output_dimensionality"
        )
        return GoogleGenerativeAIEmbeddings(**gemini_kwargs)

    elif provider == EmbeddingProvider.HUGGING_FACE.value:
        return get_embedding_server_embeddings(
            model_name,
            trust_remote_code=bool(configuration.get("trustRemoteCode")),
        )

    elif provider == EmbeddingProvider.JINA_AI.value:
        from app.utils.custom_embeddings import JinaEmbeddings

        return JinaEmbeddings(
            model_name=model_name,
            jina_api_key=configuration['apiKey'],
        )

    elif provider == EmbeddingProvider.MISTRAL.value:
        from langchain_mistralai import MistralAIEmbeddings

        mistral_kwargs: Dict[str, Any] = dict(
            model=model_name,
            api_key=configuration['apiKey'],
        )
        if sdk_retries is not None:
            mistral_kwargs["max_retries"] = sdk_retries + 1  # its tenacity layer counts attempts
        _set_embedding_dimensions_kwarg(mistral_kwargs, dimensions)
        return MistralAIEmbeddings(**mistral_kwargs)


    elif provider == EmbeddingProvider.OLLAMA.value:
        from langchain_ollama import OllamaEmbeddings

        ollama_embedding_url = configuration.get("endpoint") or os.getenv(
            "OLLAMA_API_URL", "http://localhost:11434"
        )
        return _guard_clients(OllamaEmbeddings(
            model=model_name,
            base_url=ollama_embedding_url,
            client_kwargs=_ollama_client_kwargs(configuration),
        ), _OWN_CLIENTS, ollama_embedding_url)

    elif provider == EmbeddingProvider.OPENAI.value:
        from langchain_openai.embeddings import OpenAIEmbeddings

        openai_endpoint = (configuration.get("endpoint") or "").strip() or None
        openai_kwargs: Dict[str, Any] = dict(
            model=model_name,
            api_key=configuration["apiKey"],
            organization=configuration.get("organizationId"),
        )
        if openai_endpoint:
            openai_kwargs["base_url"] = openai_endpoint
            openai_kwargs["check_embedding_ctx_length"] = _accepts_token_array_embedding_input(
                openai_endpoint
            )
        _set_embedding_dimensions_kwarg(openai_kwargs, dimensions)
        _set_openai_client_limits_kwargs(openai_kwargs, provider, openai_endpoint)
        if openai_endpoint:
            return _guard_clients(
                OpenAIEmbeddings(**openai_kwargs),
                _OPENAI_RESOURCE_CLIENTS,
                openai_endpoint,
            )
        return OpenAIEmbeddings(**openai_kwargs)

    elif provider == EmbeddingProvider.AWS_BEDROCK.value:
        bedrock_client = _create_bedrock_client(
            configuration, allow_ambient=_ambient_cloud_credentials_allowed(config), sdk_retries=sdk_retries,
        )
        return _bedrock_embeddings_class()(
            model_id=model_name,
            client=bedrock_client,
            region_name=bedrock_region(configuration),
        )

    elif provider == EmbeddingProvider.SENTENCE_TRANSFOMERS.value:
        return get_embedding_server_embeddings(
            model_name,
            trust_remote_code=bool(configuration.get("trustRemoteCode")),
        )

    elif provider == EmbeddingProvider.OPENAI_COMPATIBLE.value:
        from langchain_openai.embeddings import OpenAIEmbeddings

        base_url = configuration['endpoint']
        compat_kwargs: Dict[str, Any] = dict(
            model=model_name,
            api_key=configuration['apiKey'],
            base_url=base_url,
            check_embedding_ctx_length=_accepts_token_array_embedding_input(base_url),
        )
        _set_embedding_dimensions_kwarg(compat_kwargs, dimensions)
        _set_openai_client_limits_kwargs(compat_kwargs, provider, base_url, rate_limit_of(configuration), on_gpu=served_on_gpu(configuration))
        return _guard_clients(OpenAIEmbeddings(**compat_kwargs), _OPENAI_RESOURCE_CLIENTS, configuration.get("endpoint"))

    elif provider == EmbeddingProvider.OPENROUTER.value:
        from langchain_openai.embeddings import OpenAIEmbeddings

        or_emb_kwargs: Dict[str, Any] = dict(
            model=model_name,
            api_key=configuration['apiKey'],
            base_url=OPENROUTER_BASE_URL,
            check_embedding_ctx_length=_accepts_token_array_embedding_input(OPENROUTER_BASE_URL),
        )
        _set_embedding_dimensions_kwarg(or_emb_kwargs, dimensions)
        _set_openai_client_limits_kwargs(or_emb_kwargs, provider, OPENROUTER_BASE_URL)
        return OpenAIEmbeddings(**or_emb_kwargs)

    elif provider == EmbeddingProvider.LM_STUDIO.value:
        from langchain_openai.embeddings import OpenAIEmbeddings

        lms_emb_kwargs: Dict[str, Any] = dict(
            model=model_name,
            api_key=configuration.get("apiKey") or "lm-studio",
            base_url=configuration["endpoint"],
            check_embedding_ctx_length=False,
        )
        _set_embedding_dimensions_kwarg(lms_emb_kwargs, dimensions)
        _set_openai_client_limits_kwargs(lms_emb_kwargs, provider, configuration["endpoint"], rate_limit_of(configuration), on_gpu=served_on_gpu(configuration))
        return _guard_clients(OpenAIEmbeddings(**lms_emb_kwargs), _OPENAI_RESOURCE_CLIENTS, configuration.get("endpoint"))

    elif provider == EmbeddingProvider.LITELLM_PROXY.value:
        from langchain_openai.embeddings import OpenAIEmbeddings

        llp_emb_kwargs: Dict[str, Any] = dict(
            model=model_name,
            api_key=configuration.get("apiKey"),
            base_url=configuration["endpoint"],
            check_embedding_ctx_length=False,
        )
        _set_embedding_dimensions_kwarg(llp_emb_kwargs, dimensions)
        _set_openai_client_limits_kwargs(llp_emb_kwargs, provider, configuration["endpoint"], rate_limit_of(configuration), on_gpu=served_on_gpu(configuration))
        return _guard_clients(OpenAIEmbeddings(**llp_emb_kwargs), _OPENAI_RESOURCE_CLIENTS, configuration.get("endpoint"))

    elif provider == EmbeddingProvider.TOGETHER.value:
        from app.utils.custom_embeddings import TogetherEmbeddings

        together_kwargs: Dict[str, Any] = dict(
            model=model_name,
            api_key=configuration['apiKey'],
            base_url=configuration['endpoint'],
        )
        _set_embedding_dimensions_kwarg(together_kwargs, dimensions)
        _set_openai_client_limits_kwargs(together_kwargs, provider, configuration.get("endpoint"))
        return _guard_clients(TogetherEmbeddings(**together_kwargs), _OPENAI_RESOURCE_CLIENTS, configuration.get("endpoint"))

    elif provider == EmbeddingProvider.VOYAGE.value:
        from app.utils.custom_embeddings import VoyageEmbeddings

        voyage_kwargs: dict[str, Any] = {
            "model": model_name,
            "voyage_api_key": configuration['apiKey'],
            # Its requests run in `to_thread_settled`, which waits for a stalled one: only this bounds the wait.
            "request_timeout": REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
        }
        if sdk_retries is not None:
            voyage_kwargs["max_retries"] = sdk_retries + 1  # its tenacity layer counts attempts
        return VoyageEmbeddings(**voyage_kwargs)

    elif provider == EmbeddingProvider.VERTEX_AI.value:
        from langchain_google_genai import GoogleGenerativeAIEmbeddings

        creds = _vertex_credentials(configuration)
        project = configuration["project"]
        vertex_emb_kwargs: Dict[str, Any] = dict(
            model=model_name,
            project=project,
            location=_vertex_location(configuration),
            credentials=creds,
        )
        _set_embedding_dimensions_kwarg(vertex_emb_kwargs, dimensions, key="output_dimensionality")
        return GoogleGenerativeAIEmbeddings(**vertex_emb_kwargs)

    raise ModelSettingsError("PipesHub doesn't support this embedding provider. Choose another provider, then try again.")

# Bedrock/Anthropic snapshot suffixes (e.g. 20250219) are not x.y minors.
_CLAUDE_SNAPSHOT_DATE_MIN = 100

# Bounded: a name that repeats "claude" is otherwise read to its end from every one of them.
_CLAUDE_TIER_PATTERN = r"([a-z]{1,32})"


def _claude_version_minor(raw: str | None) -> int | None:
    if raw is None:
        return None
    value = int(raw)
    if value >= _CLAUDE_SNAPSHOT_DATE_MIN:
        return None
    return value


def _parse_claude_version(
    model_name: str | None,
) -> tuple[str | None, int, int | None] | None:
    """Parse Claude tier/major/minor from API, Bedrock, and Vertex IDs.

    Handles both ``claude-sonnet-4-5`` and dated ``claude-3-7-sonnet-20250219``
    shapes. Snapshot dates are not treated as minor versions.
    """
    if not model_name:
        return None
    lowered = model_name.lower()
    if "claude" not in lowered:
        return None

    match = re.search(
        rf"claude[-_]?{_CLAUDE_TIER_PATTERN}[-_]?(\d+)(?:[-_.](\d+))?",
        lowered,
    )
    if match:
        return match.group(1), int(match.group(2)), _claude_version_minor(match.group(3))

    match = re.search(
        rf"claude[-_]?(\d+)(?:[-_.](\d+))?[-_]?{_CLAUDE_TIER_PATTERN}",
        lowered,
    )
    if match:
        return match.group(3), int(match.group(1)), _claude_version_minor(match.group(2))

    return None


def _get_anthropic_max_tokens(model_name: str) -> int:
    """Gets the max output tokens for an Anthropic model based on its name.

    Claude 3.7, Claude 4, and Claude 4.5 support 64K output tokens (GA
    thinking cap on 3.7). Claude 4.6+ and Claude 5.x use 16K. Legacy or
    unrecognised models fall back to 4096.
    """
    lowered = model_name.lower() if model_name else ""
    parsed = _parse_claude_version(model_name)
    if parsed is not None:
        _tier, major, minor = parsed
        if major >= 5:
            return MAX_OUTPUT_TOKENS_CLAUDE_MODERN
        if major == 4:
            if minor is not None and minor >= 6:
                return MAX_OUTPUT_TOKENS_CLAUDE_MODERN
            return MAX_OUTPUT_TOKENS_CLAUDE_4_5
        if major == 3 and minor is not None and minor >= 7:
            return MAX_OUTPUT_TOKENS_CLAUDE_4_5
    if "4.5" in lowered:
        return MAX_OUTPUT_TOKENS_CLAUDE_4_5
    return MAX_OUTPUT_TOKENS


def _anthropic_supports_sampling_params(model_name: str | None) -> bool:
    """Whether the given Claude model accepts ``temperature``/``top_p``/``top_k``.

    Anthropic removed sampling parameters starting with Claude Opus 4.7:
    any non-default value returns a 400 "deprecated for this model" error.
    The same direction is expected for future Claude families, so we also
    disable sampling params for any Claude major version >= 5.

    Matches model IDs like ``claude-opus-4-7``, ``claude-opus-4.7``,
    ``claude-sonnet-5``, and Bedrock/Vertex variants that embed the same
    version suffix.
    """
    if not model_name:
        return True

    lowered = model_name.lower()
    if "claude" not in lowered:
        return True

    parsed = _parse_claude_version(model_name)
    if parsed is None:
        return True

    tier, major, minor = parsed

    if major >= 5:
        return False

    if tier == "opus" and major == 4 and minor is not None and minor >= 7:
        return False

    return True

_OPENAI_EFFORT_MAP: Dict[str, str] = {
    "none": "none",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "xhigh",
}

# xAI's Grok reasoning models (grok-4.3, grok-4.5) only document
# none/low/medium/high for `reasoning_effort` — there is no 'max' or 'xhigh'
# tier, so 'max' is clamped to 'high' instead of reusing OpenAI's map.
# See https://docs.x.ai/developers/model-capabilities/text/reasoning.
_XAI_EFFORT_MAP: Dict[str, str] = {
    "none": "none",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "high",
}

# MiniMax's OpenAI-compatible endpoint doesn't document a 'max' or 'xhigh'
# reasoning tier (its M2/M3 docs only mention low/medium/high, or
# minimal/low/medium/high/none for the newer Responses-style API), so 'max'
# is clamped to 'high' rather than sending OpenAI's 'xhigh'.
# See https://platform.minimax.io/docs/api-reference/text-openai-api.
_MINIMAX_EFFORT_MAP: Dict[str, str] = {
    "none": "none",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "high",
}

# Fireworks' `reasoning_effort` documents none/low/medium/high/max as the
# OpenAI-compatible string values it accepts — 'max' is a real supported
# tier there, unlike OpenAI where our platform's 'max' maps to 'xhigh', so
# Fireworks is left as an identity mapping instead of reusing OpenAI's map.
# See https://docs.fireworks.ai/api-reference/post-chatcompletions.
_FIREWORKS_EFFORT_MAP: Dict[str, str] = {
    "none": "none",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "max",
}

_GEMINI_EFFORT_MAP: Dict[str, str] = {
    "none": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "high",
}

_ANTHROPIC_EFFORT_MAP: Dict[str, str] = {
    "none": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "max",
}

# LM Studio's OpenAI-compatible `/v1/chat/completions` only documents
# low/medium/high for `reasoning_effort` (see lmstudio.ai/docs/developer/rest/chat
# and lmstudio-ai/lmstudio-bug-tracker#1250) — unlike OpenAI itself it has no
# 'none'/'xhigh' tier, so both ends of our platform range are clamped to the
# nearest value LM Studio actually accepts rather than reusing the OpenAI map.
_LM_STUDIO_EFFORT_MAP: Dict[str, str] = {
    "none": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "high",
}

# Ollama's `think` field (surfaced by langchain-ollama's `reasoning` constructor
# kwarg) accepts `False` to disable thinking or one of "low"/"medium"/"high" to
# tune it — no "none" string (use `False`) and no "max" tier yet, so we clamp
# 'max' to 'high'. See https://docs.ollama.com/capabilities/thinking.
_OLLAMA_EFFORT_MAP: Dict[str, bool | str] = {
    "none": False,
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "high",
}

# Providers that speak OpenAI's `reasoning_effort` string values as-is
# (none/low/medium/high/xhigh). OpenRouter, Atlas Cloud, and LiteLLM proxy
# are passthrough layers so they get the OpenAI value set; providers with
# their own documented reasoning tiers (Fireworks, MiniMax, XAI) use
# dedicated maps below instead, since they reject 'xhigh'.
_OPENAI_FAMILY = frozenset({
    LLMProvider.OPENAI.value,
    LLMProvider.AZURE_OPENAI.value,
    LLMProvider.AZURE_AI.value,
    LLMProvider.OPENAI_COMPATIBLE.value,
    LLMProvider.LITELLM_PROXY.value,
    LLMProvider.OPENROUTER.value,
    LLMProvider.ATLASCLOUD.value,
})

_GEMINI_FAMILY = frozenset({
    LLMProvider.GEMINI.value,
    LLMProvider.VERTEX_AI.value,
})

# LangChain sends reasoning_effort to Gemini as thinking_level, which only Gemini 3+
# accepts; 2.5 and older 400 with "Thinking level is not supported for this model".
_GEMINI_PRE_THINKING_LEVEL = re.compile(
    r"^(?:models/)?(?:gemini-[12](?:[.-]|$)|gemma)", re.IGNORECASE
)
# Gemini 2.5 takes a token budget instead. Google's own values for each effort:
# https://ai.google.dev/gemini-api/docs/openai#thinking
_GEMINI_25_THINKING = re.compile(
    r"^(?:models/)?gemini-2[.-]5-(?:pro|flash)(?!.*(?:image|tts|audio))", re.IGNORECASE
)
_GEMINI_25_BUDGETS = {"minimal": 1024, "low": 1024, "medium": 8192, "high": 24576, "max": 24576}

# Direct OpenAI and Azure OpenAI reject `reasoning_effort` combined with
# function tools on /v1/chat/completions for the entire gpt-5.x family
# ("Function tools with reasoning_effort are not supported ... in
# /v1/chat/completions. To use function tools, use /v1/responses ...").
# These two providers must be routed through the Responses API instead.
# Third-party OpenAI-compatible providers (OpenRouter, LiteLLM proxy,
# Fireworks, MiniMax, XAI, LM Studio) don't expose /v1/responses, so they
# keep using `reasoning_effort` as-is — UNLESS they're proxying an actual
# OpenAI gpt-5.x model (see `_is_openai_gpt5_model` below), in which case
# they hit this same restriction and must also switch.
_RESPONSES_API_PROVIDERS = frozenset({
    LLMProvider.OPENAI.value,
    LLMProvider.AZURE_OPENAI.value,
})

# OpenAI's own API is also reachable through the generic OpenAI-compatible
# provider (endpoint set to https://api.openai.com/v1), which hits the same
# Chat Completions restriction, so the decision is endpoint-aware and not
# provider-only. Only OpenAI's official hosts are matched — a self-hosted or
# proxy endpoint that merely speaks the OpenAI protocol has no /v1/responses.


def _is_openai_custom_endpoint(provider: str, base_url: str | None) -> bool:
    """A custom base URL on the native OpenAI provider is some other server.
    It does not implement /v1/responses just because the provider id is openAI."""
    return (
        provider == LLMProvider.OPENAI.value
        and bool(base_url)
        and not _targets_openai_responses_api(base_url)
    )


def _targets_openai_responses_api(base_url: str | None) -> bool:
    return is_openai_api_url(base_url)


# The efforts Groq documents for Qwen 3.8 (none/default/low/medium/high, https://console.groq.com/docs/reasoning), and
# the first guess for a newer Qwen or another host. Hosts differ for the same model: what one refuses is corrected from
# its own answer (`app/utils/refused_effort.py`).
_QWEN_38_EFFORT_MAP: Dict[str, str] = {
    "none": "none",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "high",
}

# The chat template Qwen 3.8's open weights ship with, which a self-hosted server (vLLM, SGLang) renders, takes only
# low, medium and xhigh and raises on anything else; Alibaba Cloud reads high and max as xhigh too.
# See https://huggingface.co/Qwen/Qwen3.8-27B/blob/main/chat_template.jinja.
_QWEN_38_WEIGHTS_EFFORT_MAP: dict[str, str] = {
    "none": "none",
    "low": "low",
    "medium": "medium",
    "high": "xhigh",
    "max": "xhigh",
}

# Dotted IDs: qwen/qwen3.8-27b, Qwen3.8-Max, qwen3.5:9b. Require the dot so
# `qwen3-8b` (8B params of Qwen 3) is not mistaken for version 3.8.
_QWEN_DOTTED_VERSION_RE = re.compile(r"(?:^|/)qwen[-_]?(\d+)\.(\d+)", re.IGNORECASE)
# Undotted major-only: qwen4, qwen-4-plus. Does not consume a following
# param-size (`qwen3-32b` → 3.0, which is older than 3.8).
_QWEN_MAJOR_VERSION_RE = re.compile(r"(?:^|/)qwen[-_]?(\d+)(?:[-_]|$)", re.IGNORECASE)


def _parse_qwen_version(model_name: str | None) -> tuple[int, int] | None:
    """Return ``(major, minor)`` for a Qwen model ID, or ``None``.

    ``qwen/qwen3.8-27b`` → (3, 8); ``qwen3-32b`` → (3, 0); ``qwen4-plus`` →
    (4, 0). Non-Qwen names return ``None``.
    """
    if not model_name or "qwen" not in model_name.lower():
        return None
    dotted = _QWEN_DOTTED_VERSION_RE.search(model_name)
    if dotted:
        return int(dotted.group(1)), int(dotted.group(2))
    major = _QWEN_MAJOR_VERSION_RE.search(model_name)
    if major:
        return int(major.group(1)), 0
    return None


def _is_qwen_38_or_later(model_name: str | None) -> bool:
    parsed = _parse_qwen_version(model_name)
    return parsed is not None and parsed >= (3, 8)


def _qwen_38_effort_map(provider: str, model_name: str | None, base_url: str | None) -> dict[str, str]:
    """The efforts to try first: the open weights' for Qwen 3.8 on an OpenAI-compatible server other than Groq's."""
    host = urlsplit(base_url or "").hostname or ""
    on_groq = host == "groq.com" or host.endswith(".groq.com")
    if provider == LLMProvider.OPENAI_COMPATIBLE.value and not on_groq and _parse_qwen_version(model_name) == (3, 8):
        return _QWEN_38_WEIGHTS_EFFORT_MAP
    return _QWEN_38_EFFORT_MAP


# LLM routers/gateways (Requesty, OpenRouter, LiteLLM proxy, and similar)
# commonly proxy requests for OpenAI's own "gpt-5.x" models straight through
# to OpenAI's real backend under an `openAICompatible`/`litellmProxy`/
# `openRouter` config entry, without the caller ever pointing `base_url` at
# `api.openai.com` directly. Those requests still hit the exact same Chat
# Completions restriction as the direct provider — and, since these routers
# exist specifically to be OpenAI-protocol compatible, they expose a
# matching `/v1/responses` endpoint at the same base URL for this reason
# (confirmed for Requesty and OpenRouter). Detecting by model name (rather
# than by host) is what makes this work regardless of which router/proxy
# sits in front of the real OpenAI model.
#
# o-series reasoning models (o3, o4-mini, ...) are intentionally excluded:
# they support `reasoning_effort` + bound tools on Chat Completions today
# (with a documented, non-fatal loss of cross-turn reasoning persistence),
# unlike gpt-5.x which hard-rejects the combination with a 400.
#
# The later generations (gpt-6, gpt-6.1, ...) behave the same way: Azure
# OpenAI answers "'temperature' does not support 0.2 with this model" for
# gpt-6-luna and gpt-6.1-sol, and refuses reasoning with tools on Chat
# Completions. So the major version is any single digit from 5 up, the same
# range `_BEDROCK_OPENAI_GPT_RE` uses. A single digit keeps `gpt-50` out.
_OPENAI_GPT5_MODEL_PATTERN = re.compile(r"(?:^|/)gpt-[5-9](?:\.\d+)?(?:[-_]|$)", re.IGNORECASE)

# gpt-5-chat / gpt-5.x-chat-latest are non-reasoning chat variants: they
# don't accept a `reasoning`/`reasoning_effort` value at all and must never
# be routed to the Responses API or forced onto temperature=1 for that
# reason — langchain-openai itself special-cases them the same way
# (`"chat" not in model_lower`, `validate_temperature`/
# `_construct_responses_api_payload` in langchain_openai's chat_models/base.py).
_OPENAI_GPT5_CHAT_PATTERN = re.compile(r"(?:^|/|\bopenai\.)gpt-[5-9](?:\.\d+)?-chat(?:[-_]|$)", re.IGNORECASE)


def _is_openai_gpt5_model(model_name: str | None) -> bool:
    """True for OpenAI's gpt-5 family and the generations after it (gpt-6,
    gpt-6.1, ...), excluding their non-reasoning ``-chat`` variants."""
    if not model_name:
        return False
    if _OPENAI_GPT5_CHAT_PATTERN.search(model_name):
        return False
    return bool(_OPENAI_GPT5_MODEL_PATTERN.search(model_name))


def _default_temperature(
    configuration: dict[str, Any], config: dict[str, Any], model_name: str | None,
    *, provider: str = "",
) -> float:
    """Default ``temperature`` for a provider's constructor kwargs.

    OpenAI gpt-5.x and later (and o-series) reasoning models only accept
    ``temperature=1`` (any other value 400s on both Chat Completions and the
    Responses API) — this is the one check shared verbatim by every provider
    branch below that constructs a LangChain client, so it lives here once
    instead of being copy-pasted per branch (it previously was, with a plain
    ``"gpt-5" in model_name`` substring check that also mis-fired on
    ``gpt-5-chat-latest``, which has no such restriction).

    ``config["isReasoning"]`` alone is deliberately NOT enough to force
    ``temperature=1`` — it's a platform flag meaning "this model reasons",
    not "this model is OpenAI's own and has OpenAI's specific sampling
    restriction". Providers/gateways such as Azure AI Foundry, LM Studio,
    LiteLLM proxy, and OpenRouter route ``isReasoning=True`` requests to
    plenty of non-OpenAI reasoning models (Llama, Mistral, DeepSeek, Qwen,
    Gemini, ...) that have no such restriction and whose configured
    temperature should be respected. It's only trusted as a fallback signal
    (alongside ``_is_openai_gpt5_model``, which can miss a custom deployment
    alias that doesn't literally contain "gpt-5", or an o-series model,
    which that name check doesn't match at all) when ``provider`` guarantees
    the backend actually is OpenAI's own API (``_RESPONSES_API_PROVIDERS``:
    direct OpenAI or Azure OpenAI).
    """
    is_reasoning_model = _is_openai_gpt5_model(model_name) or (
        provider in _RESPONSES_API_PROVIDERS and bool(config.get("isReasoning", False))
    )
    return 1 if is_reasoning_model else configuration.get("temperature", 0.2)


MODEL_DEFAULT_REASONING_EFFORT_KEY = "defaultReasoningEffort"


def model_default_reasoning_effort(config: dict[str, Any]) -> str | None:
    """The reasoning effort an admin set on this model, or ``None`` if none is set.

    The AI models settings API saves it inside ``configuration``, the only
    part of a model entry that keeps fields it does not list. A top-level
    key is read only when ``configuration`` has none.
    """
    configuration = config.get("configuration")
    raw = configuration.get(MODEL_DEFAULT_REASONING_EFFORT_KEY) if isinstance(configuration, dict) else None
    if raw is None or not str(raw).strip():
        raw = config.get(MODEL_DEFAULT_REASONING_EFFORT_KEY)
    if raw is None or not str(raw).strip():
        return None
    value = str(raw).strip()
    if value not in REASONING_EFFORT_VALUES:
        raise ValueError(
            f"This model's default reasoning effort is '{value}', which isn't a valid "
            "choice. Set it to low, medium, high or max, or remove it to use the "
            "platform default."
        )
    return value


MODEL_CUSTOM_REASONING_EFFORT_KEY = "customReasoningEffort"
_CUSTOM_REASONING_EFFORT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
# Their models are built without an effort.
_PROVIDERS_WITHOUT_EFFORT = frozenset({
    LLMProvider.COHERE.value, LLMProvider.GROQ.value, LLMProvider.MISTRAL.value, LLMProvider.TOGETHER.value,
})


def model_custom_reasoning_effort(config: dict[str, Any]) -> str | None:
    """The effort an admin typed for this model, sent to the provider as typed, or ``None``.

    A key of its own: ``defaultReasoningEffort`` is a closed set in the API, and its values are translated for each
    provider, so a typed "max" could not be told from the platform's Max. A level set beside it wins.
    """
    configuration = config.get("configuration")
    if not isinstance(configuration, dict) or str(configuration.get(MODEL_DEFAULT_REASONING_EFFORT_KEY) or "").strip():
        return None
    raw = configuration.get(MODEL_CUSTOM_REASONING_EFFORT_KEY)
    if raw is None or raw == "":
        return None
    value = raw.strip() if isinstance(raw, str) else None
    if value == "":
        return None
    if value is None or not _CUSTOM_REASONING_EFFORT.fullmatch(value):
        raise ValueError(
            "This model's custom reasoning effort is not valid. Use up to 32 letters, digits, dots, dashes or "
            "underscores, starting with a letter or digit."
        )
    if value.lower() == "none":
        raise ValueError(
            "This model's custom reasoning effort cannot be 'none': some models call tools wrongly without thinking. "
            "Use the lowest effort the model takes."
        )
    return value


def custom_effort_problem(provider: str, config: dict[str, Any], model_name: str) -> str | None:
    """Why this model's custom effort would not reach the provider as typed, in words for the admin saving it."""
    custom = model_custom_reasoning_effort(config)
    if custom is None or not config.get("isReasoning"):
        return None
    if _is_local_entry(provider, config):
        return (
            "A custom reasoning effort cannot be used on a local model: PipesHub limits its thinking itself. "
            "Choose a level instead."
        )
    ignored = f"{model_name} takes no reasoning effort. Set the default reasoning effort to Platform default."
    if provider in _PROVIDERS_WITHOUT_EFFORT:
        return ignored
    configuration = config.get("configuration") or {}
    if provider == LLMProvider.AWS_BEDROCK.value:
        chosen = configuration.get("provider")
        chosen = configuration.get("customProvider") if chosen == "other" else chosen
        fields = _bedrock_additional_model_request_fields(
            None, config, provider_in_bedrock=resolve_bedrock_provider(chosen, model_name), model_name=model_name,
        )
        thinking = fields.get("thinking") or {}
        if "budget_tokens" in thinking and custom not in _BEDROCK_ANTHROPIC_THINKING_BUDGETS:
            return _takes_only(model_name, _BEDROCK_ANTHROPIC_THINKING_BUDGETS)
        return None if fields else ignored
    sent_as = provider
    if provider == LLMProvider.AZURE_AI.value and "claude" in model_name:
        sent_as = LLMProvider.ANTHROPIC.value
    if not _reasoning_effort_kwargs(
        None, config, provider=sent_as, base_url=configuration.get("endpoint"), model_name=model_name,
    ):
        return _takes_only(model_name, _GEMINI_25_BUDGETS) if _GEMINI_25_THINKING.match(model_name) else ignored
    if sent_as == LLMProvider.ANTHROPIC.value:
        from langchain_anthropic import ChatAnthropic as Client
    elif sent_as in _GEMINI_FAMILY and not _GEMINI_25_THINKING.match(model_name):
        from langchain_google_genai import ChatGoogleGenerativeAI as Client
    else:
        return None
    # These two clients refuse a value they do not know before anything is sent.
    accepted = _literal_values(Client.model_fields["reasoning_effort"].annotation)
    return _takes_only(model_name, accepted) if accepted and custom not in accepted else None


def _takes_only(model_name: str, efforts: Iterable[str]) -> str:
    return f"{model_name} takes only these reasoning efforts here: {', '.join(efforts)}."


def _literal_values(annotation: object) -> list[str]:
    if get_origin(annotation) is Literal:
        return [value for value in get_args(annotation) if isinstance(value, str)]
    return [value for part in get_args(annotation) for value in _literal_values(part)]


def _is_local_entry(provider: str, config: dict[str, Any]) -> bool:
    from app.ai_mode.provider_targets import entry_is_local

    return entry_is_local("llm", {**config, "provider": config.get("provider") or provider})


def background_settings(
    provider: str, config: dict[str, Any], reasoning_effort: str | None,
) -> tuple[dict[str, Any], str | None]:
    """The entry and effort to build a helper's or indexing's model with.

    With Reasoning unticked no effort is sent, and a self-hosted model that thinks unless told otherwise then thinks at
    its own default, often the highest, on every document. Such a call asks an OpenAI-compatible server for no thinking
    instead. Not for the low effort the caller named: a server may read any effort as a request to think (vLLM sets
    ``enable_thinking`` from it), which would start thinking on models that do not by default. A server that takes no
    such setting is asked again without it (`app/utils/refused_effort.py`). Chat is left as it was: without thinking
    some models call tools wrongly (see `_reasoning_effort_kwargs`).
    """
    configuration = config.get("configuration") or {}
    if (
        reasoning_effort is None
        or config.get("isReasoning")
        or provider != LLMProvider.OPENAI_COMPATIBLE.value
        or _is_local_entry(provider, config)
        or _targets_openai_responses_api(configuration.get("endpoint"))
        or any(_is_openai_gpt5_model(name) for name in iter_model_names(configuration))
    ):
        return config, reasoning_effort
    return {**config, "isReasoning": True, "allowDisabledReasoning": True}, "none"


def _reasoning_effort_kwargs(
    reasoning_effort: str | None,
    config: dict[str, Any],
    *,
    provider: str = "",
    base_url: str | None = None,
    model_name: str | None = None,
    api_mode: str | None = None,
) -> Dict[str, Any]:
    """Build the constructor kwarg for LangChain's standard ``reasoning_effort``
    parameter (langchain-core>=1.5.2), gated on the model being flagged as
    reasoning-capable in its configuration.

    Returns an empty dict when the model isn't reasoning-capable — passing the
    kwarg to a non-reasoning model integration raises ``UnsupportedParamsError``
    in LangChain, so callers must never pass it unconditionally.

    When ``reasoning_effort`` is absent (no explicit user choice and no agent
    default), a reasoning-capable model uses the default set on the model
    itself (``model_default_reasoning_effort``), else ``DEFAULT_REASONING_EFFORT``
    ("high") rather than silently omitting the parameter and letting each
    provider fall back to its own default — those vary per provider/model and
    are often a lower, cheaper tier than a user picking a "reasoning" model
    would expect.

    An explicit ``"none"`` is silently floored to ``REASONING_MANDATORY_FALLBACK_EFFORT``
    ("low") rather than actually disabling reasoning. Fully disabling reasoning
    makes some models prone to hallucinating malformed/oversized tool-call
    names once reasoning stops constraining their output (see
    ``app/agent_loop_lib/tools/executor.py::_collapse_repeated_name`` and
    ``app/agents/agent_loop/converters.py::_clamp_tool_call_name`` for the
    defenses against that once it happens anyway). The frontend no longer
    offers "none" as a choice (see ``REASONING_EFFORT_OPTIONS`` in
    ``model-selector-panel.tsx``); this floor is what makes it safe to still
    accept "none" on the wire from already-persisted conversations/agents
    instead of rejecting them.

    A custom effort (``model_custom_reasoning_effort``) skips every translation
    below and is sent as typed, in the same field.

    Provider-specific translation is applied because each provider accepts
    different value sets:
    - OpenAI/Azure/OpenRouter/LiteLLM proxy: none, low, medium, high, xhigh
      (no 'max' on older models)
    - Fireworks: none, low, medium, high, max (no 'xhigh')
    - MiniMax, XAI: none, low, medium, high (no 'max' or 'xhigh'; 'max' is
      clamped to 'high')
    - Qwen 3.8 on an OpenAI-compatible server: low, medium, xhigh; Qwen 3.8+
      elsewhere: none, low, medium, high (`_qwen_38_effort_map`)
    - Gemini 3+: minimal, low, medium, high (no 'none' or 'max'); 2.5: a
      ``thinking_budget``, for an effort someone chose; older: nothing
    - Anthropic: low, medium, high, xhigh, max (no 'none')
    - LM Studio: low, medium, high (no 'none' or 'max')
    - Ollama: False, low, medium, high (no 'none' string or 'max')

    Requests that reach an actual OpenAI gpt-5.x model with reasoning
    genuinely turned on additionally route through the Responses API
    (``reasoning`` + ``use_responses_api=True``) rather than the legacy
    ``reasoning_effort`` kwarg, because Chat Completions rejects reasoning
    effort combined with bound tools for that model family. This is detected
    two ways, since the model can be reached several ways:
    - Provider is direct OpenAI or Azure OpenAI (``_RESPONSES_API_PROVIDERS``).
    - The configured ``base_url`` is OpenAI's own host, or ``model_name``
      itself matches the ``gpt-5.x`` family — the latter covers routers/
      gateways (Requesty, OpenRouter, LiteLLM proxy, a generic
      OpenAI-compatible entry, ...) that transparently forward to OpenAI's
      real backend under a different host.
    The post-mapping ``effort != "none"`` guard on this switch is now purely
    defensive: since ``"none"`` is floored to ``REASONING_MANDATORY_FALLBACK_EFFORT``
    up front (see above), no provider map below ever actually produces
    ``"none"`` as its output. It's kept because OpenAI's own error for this
    restriction states Chat Completions works fine with reasoning effort set
    to ``"none"`` even with bound tools — if a future caller legitimately
    needs that combination again, the guard is already in place to keep
    reasoning-off on the plain ``reasoning_effort`` kwarg for every provider
    rather than routing it through the newer Responses API code path.

    The Responses API ``reasoning`` dict is deliberately kept to just
    ``{"effort": ...}`` — no ``"summary"`` key. Requesting a summary needs
    the caller's OpenAI organization to be Verified and 400s otherwise, and
    some Azure OpenAI / gateway Responses API implementations reject the
    field outright even when verified upstream, so it's opt-in territory we
    don't control from here rather than something safe to default to.

    Ollama is a special case: LangChain's ``ChatOllama`` doesn't expose a
    ``reasoning_effort`` constructor kwarg at all — it uses ``reasoning``
    (bool | str), which maps onto Ollama's native ``think`` field rather than
    the OpenAI-style ``reasoning_effort`` body parameter. Callers must read
    the ``"reasoning"`` key from the returned dict for this provider instead.

    ``api_mode`` overrides the heuristic above with a fact *learned* at
    runtime by ``LangChainTransport`` from an actual provider rejection
    (see ``app/utils/llm_api_mode_store.py``), rather than guessed from the
    model name / base_url:
    - ``LLMApiMode.NO_REASONING_WITH_TOOLS``: this model's provider/gateway
      rejects reasoning together with bound tools on *both* API shapes —
      skip reasoning entirely (identical to ``isReasoning`` being off).
    - ``LLMApiMode.RESPONSES``: this model needs the Responses API even
      though the name/host heuristic didn't detect it — take that branch
      whenever ``provider in _OPENAI_FAMILY`` (still gated on
      ``effort != "none"`` like the heuristic path). It also applies with
      ``isReasoning`` off: a model that reasons by default (Azure's gpt-6)
      refuses tools on Chat Completions even with no reasoning setting, so
      it gets ``use_responses_api`` alone. Neither path applies to Qwen 3.8+
      or to the native OpenAI provider pointed at another server, which
      have no /v1/responses. Gated on the provider family, not applied
      unconditionally, because ``api_mode`` is looked up only by
      ``(model_key, model_name)`` with no provider check — an unrelated
      provider reusing the same pair (e.g. after reconfiguring a model
      entry) must not have ``use_responses_api``/``reasoning`` (ChatOpenAI-
      only kwargs) forced onto a non-OpenAI-family constructor like
      ``ChatAnthropic`` or ``ChatGoogleGenerativeAI``.
    - ``LLMApiMode.REASONING_MANDATORY``: this model/gateway rejects an
      explicit ``"none"`` effort outright (some OpenRouter-proxied Gemini
      models: "Reasoning is mandatory for this endpoint and cannot be
      disabled."). In practice this is now a defensive no-op for calls that
      go through this function, since ``"none"`` is already floored to
      ``REASONING_MANDATORY_FALLBACK_EFFORT`` up front regardless of
      ``api_mode`` — it's kept in case something outside this function ever
      hands a model an unfloored ``"none"``.
    """
    if not config.get("isReasoning"):
        # Reasoning is unticked, but this model was seen to refuse tools on
        # Chat Completions and accept them on the Responses API (Azure's
        # gpt-6 models do this: they reason by default). Keep using the
        # Responses API, with no reasoning setting so the model keeps its own
        # default, exactly as the retry that succeeded was sent.
        if (
            api_mode == LLMApiMode.RESPONSES.value
            and provider in _OPENAI_FAMILY
            and not _is_qwen_38_or_later(model_name)
            and not _is_openai_custom_endpoint(provider, base_url)
        ):
            return {"use_responses_api": True}
        return {}

    if api_mode == LLMApiMode.NO_REASONING_WITH_TOOLS.value:
        return {}

    custom = None if reasoning_effort else model_custom_reasoning_effort(config)

    def mapped(efforts: Mapping[str, Any]) -> Any:  # noqa: ANN401 - Ollama's map has a bool
        return custom or efforts.get(effort_input, effort_input)

    local = _is_local_entry(provider, config)
    if local:
        # A local model thinks only when someone chose an effort, and "none" is off: its server starts with thinking
        # off, and a Private mode turns it on per request, capped (app/ai_mode/local_wire.py).
        effort_input = reasoning_effort or custom or model_default_reasoning_effort(config) or "none"
    else:
        effort_input = (
            reasoning_effort or custom or model_default_reasoning_effort(config) or DEFAULT_REASONING_EFFORT
        )
    if effort_input == "none" and not config.get("allowDisabledReasoning") and not local:
        # "none" is no longer offered as a UI choice (see the docstring
        # above) — floor it unconditionally rather than only when a
        # REASONING_MANDATORY fact happens to be learned for this model.
        # allowDisabledReasoning is for internal calls that want no reasoning at all.
        effort_input = REASONING_MANDATORY_FALLBACK_EFFORT

    if effort_input == "none" and provider == LLMProvider.ANTHROPIC.value:
        off = _claude_thinking_off(model_name)
        if off == "omit":
            # Any effort value would ask this model to think.
            return {}
        if off != "lowest":
            return {"thinking": {"type": off}}
        effort_input = "low"

    if provider == LLMProvider.OLLAMA.value:
        return {"reasoning": mapped(_OLLAMA_EFFORT_MAP)}
    if local and effort_input == "none" and provider == LLMProvider.LM_STUDIO.value:
        # LM Studio has no "none" effort (its map floors it to "low", which asks the model to think): a local model
        # with thinking off sends no effort at all.
        return {}

    # Before the provider's own map. Skip the Responses API — these are not OpenAI gpt-5.
    if _is_qwen_38_or_later(model_name):
        return {"reasoning_effort": mapped(_qwen_38_effort_map(provider, model_name, base_url))}

    if provider in _GEMINI_FAMILY and _GEMINI_PRE_THINKING_LEVEL.match(
        model_name or ""
    ):
        # Only for an effort someone chose: left alone, the model sets its own budget, up to 8,192 tokens, and the
        # platform's "high" would triple that.
        chosen = reasoning_effort or custom or model_default_reasoning_effort(config)
        if chosen and effort_input in _GEMINI_25_BUDGETS and _GEMINI_25_THINKING.match(model_name or ""):
            return {"thinking_budget": _GEMINI_25_BUDGETS[effort_input]}
        return {}

    effort = effort_input
    if provider in _OPENAI_FAMILY:
        effort = mapped(_OPENAI_EFFORT_MAP)
    elif provider == LLMProvider.FIREWORKS.value:
        effort = mapped(_FIREWORKS_EFFORT_MAP)
    elif provider == LLMProvider.MINIMAX.value:
        effort = mapped(_MINIMAX_EFFORT_MAP)
    elif provider == LLMProvider.XAI.value:
        effort = mapped(_XAI_EFFORT_MAP)
    elif provider == LLMProvider.LM_STUDIO.value:
        effort = mapped(_LM_STUDIO_EFFORT_MAP)
    elif provider in _GEMINI_FAMILY:
        effort = mapped(_GEMINI_EFFORT_MAP)
    elif provider == LLMProvider.ANTHROPIC.value:
        effort = mapped(_ANTHROPIC_EFFORT_MAP)
        parsed = _parse_claude_version(model_name)
        if parsed is not None and parsed[1:] == (4, 6):
            # Claude 4.6 runs with no thinking unless asked, and langchain only
            # adds adaptive thinking for models with "xhigh" (4.7+), so effort alone
            # leaves it off. `display` is left out: "summarized" is already the 4.6 default.
            return {"reasoning_effort": effort, "thinking": {"type": "adaptive"}}
        if parsed is not None and (parsed[1], parsed[2] or 0) < (4, 6) and parsed != ("opus", 4, 5):
            # `output_config.effort` starts at Opus 4.5 and Claude 4.6; Sonnet/Haiku 4.5 and older 400 on it.
            return {}

    openai_custom_endpoint = _is_openai_custom_endpoint(provider, base_url)
    needs_responses_api = effort != "none" and not openai_custom_endpoint and (
        provider in _RESPONSES_API_PROVIDERS
        or (
            provider in _OPENAI_FAMILY
            and (
                api_mode == LLMApiMode.RESPONSES.value
                or _targets_openai_responses_api(base_url)
                or _is_openai_gpt5_model(model_name)
            )
        )
    )
    if needs_responses_api:
        # No `"summary"` key: requesting a reasoning summary requires the
        # caller's OpenAI organization to be Verified (platform.openai.com
        # settings) and 400s otherwise ("Your organization must be verified
        # to generate reasoning summaries..."), and some Azure OpenAI /
        # gateway (Requesty et al.) Responses API implementations reject the
        # field outright ("Unknown parameter: 'reasoning_summary'.") even
        # when verified upstream. Reasoning effort/depth still fully applies
        # without it — only the optional textual reasoning-summary blocks
        # LangChain would otherwise surface via `content_blocks` are absent,
        # same as every other provider that doesn't emit reasoning text.
        return {
            "reasoning": {"effort": effort},
            "use_responses_api": True,
        }

    return {"reasoning_effort": effort}


# Bedrock Converse: gpt-oss only accepts low/medium/high for
# additionalModelRequestFields.reasoning_effort (no none/max/xhigh).
# GPT-5.x / GPT-6 take reasoning.effort with none..max; do not clamp.
_BEDROCK_GPT_OSS_EFFORT_MAP: Dict[str, str] = {
    "none": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "high",
}
_BEDROCK_OPENAI_EFFORT_MAP = _BEDROCK_GPT_OSS_EFFORT_MAP

# OpenAI's closed GPT-5+ models on Bedrock (GPT-5.x, GPT-6 Sol/Luna/Astra).
# Bedrock IDs are dot-delimited (``us.openai.gpt-6-luna``), so the name must be
# bare, follow a ``/`` (an inference-profile ARN), or sit under the ``openai.``
# namespace -- another provider's ``amazon.gpt-6-model`` is not OpenAI. A
# substring ``gpt[-_.]?5`` would false-positive ``gpt-50`` and mid-token names
# like ``my-gpt-5-compatible``. The major is a single digit on purpose;
# ``gpt-oss`` never matches.
_BEDROCK_OPENAI_GPT_RE = re.compile(
    r"(?:^|/|\bopenai\.)gpt-[5-9](?:\.\d+)?(?:[-_]|$)", re.IGNORECASE,
)

# Nova 2 maxReasoningEffort is low|medium|high only.
_BEDROCK_NOVA_EFFORT_MAP: Dict[str, str] = {
    "none": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "high",
}

# LiteLLM-style budget_tokens map for Claude manual extended thinking on Bedrock.
# Bedrock rejects budget_tokens < 1024.
_BEDROCK_ANTHROPIC_THINKING_BUDGETS: Dict[str, int] = {
    "low": 1024,
    "medium": 2048,
    "high": 4096,
    "max": 4096,
}

_BEDROCK_MIN_THINKING_BUDGET_TOKENS = 1024
# Visible-reply headroom so budget_tokens stays strictly below max_tokens.
_BEDROCK_THINKING_OUTPUT_RESERVE_TOKENS = 1024


def _bedrock_is_nova_2(model_name: str | None) -> bool:
    """True for Nova 2 ids such as ``amazon.nova-2-lite-v1:0`` and ``us.amazon.nova-2-lite-v1:0``."""
    if not model_name:
        return False
    return "nova-2" in model_name.lower()


def _bedrock_is_gpt_oss(model_name: str | None) -> bool:
    return bool(model_name) and "gpt-oss" in model_name.lower()


def bedrock_is_openai_gpt(model_name: str | None) -> bool:
    """GPT-5.x / GPT-6 on Bedrock Converse (Sol/Terra/Luna/Astra), not gpt-oss.

    On Converse these take ``reasoning.effort``, reject temperature, reject an
    ``image`` block inside ``toolResult``, and need ``bedrock:InvokeModel`` on
    the account's default project as well as on the inference profile.
    """
    if not model_name:
        return False
    lowered = model_name.lower()
    if "gpt-oss" in lowered:
        return False
    return bool(_BEDROCK_OPENAI_GPT_RE.search(lowered))


def gateway_omits_temperature(model_name: str | None) -> bool:
    """Whether a gateway in front of this model must send no ``temperature``.

    Gateways refuse one these models don't take (Claude 5 takes only its own, Bedrock's GPT none while reasoning), so
    the model uses its own. GPT's -chat variants don't reason.
    """
    return not _anthropic_supports_sampling_params(model_name) or (
        bedrock_is_openai_gpt(model_name) and not _OPENAI_GPT5_CHAT_PATTERN.search(model_name or "")
    )


def bedrock_inference_profile_hint(model_name: str | None) -> str | None:
    """The inference-profile IDs to use instead of a bare ``openai.gpt-*`` id.

    GPT-5.x / GPT-6 have no in-Region throughput on bedrock-runtime, so
    Converse only accepts the ``us.`` / ``global.`` profile, never the base id.
    """
    if not model_name or not bedrock_is_openai_gpt(model_name):
        return None
    name = model_name.strip()
    if not name.lower().startswith("openai."):
        return None
    return f"us.{name} or global.{name}"


def _bedrock_is_openai(provider: str, model_name: str | None) -> bool:
    if (provider or "").lower() == "openai":
        return True
    if not model_name:
        return False
    lowered = model_name.lower()
    return (
        "openai" in lowered
        or "gpt-oss" in lowered
        or bool(_BEDROCK_OPENAI_GPT_RE.search(lowered))
    )


def _bedrock_is_deepseek_r1(model_name: str | None) -> bool:
    if not model_name:
        return False
    lowered = model_name.lower()
    return "deepseek" in lowered and "r1" in lowered


def _bedrock_anthropic_uses_adaptive_thinking(model_name: str | None) -> bool:
    """Claude models that reject budget_tokens and require thinking.type=adaptive.

    Adaptive thinking is required for Claude 4.6+, Opus 4.7+, and Claude 5
    families (including Fable/Mythos). Manual ``enabled`` + budget_tokens
    returns 400 on those models.
    """
    if not model_name:
        return False

    lowered = model_name.lower()
    if "claude" not in lowered:
        return False

    if any(token in lowered for token in ("fable", "mythos")):
        return True

    parsed = _parse_claude_version(model_name)
    if parsed is not None:
        _tier, major, minor = parsed
        if major >= 5:
            return True
        if major == 4 and minor is not None and minor >= 6:
            return True
        return False

    # IDs like ``claude-4-6`` with no tier token.
    # Searched after the first "claude", not with ``claude.*``, whose time grows with the square of a name that repeats it.
    return bool(re.search(r"4[-_.]([67]|[6-9]\d)", lowered.partition("claude")[2]))


def _claude_thinking_off(model_name: str | None) -> str:
    """How to ask a Claude model for no thinking.

    ``omit``: it only thinks when asked (Claude 4.8 and older), so send no
    thinking fields. ``disabled``: Claude 5 and Haiku 5.5 think adaptively when
    the field is left out but accept ``thinking.type=disabled``.
    ``between_tools``: Sonnet 5.5 rejects ``disabled`` and takes this instead.
    ``lowest``: Opus 5.5 and later, Fable and Mythos always think; the lowest
    effort is the closest they come.
    """
    lowered = (model_name or "").lower()
    if any(token in lowered for token in ("fable", "mythos")):
        return "lowest"
    parsed = _parse_claude_version(model_name)
    if parsed is None:
        return "omit"
    tier, major, minor = parsed
    if major < 5:
        return "omit"
    at_least_5_5 = major > 5 or (minor or 0) >= 5
    if tier == "opus" and at_least_5_5:
        return "lowest"
    if tier == "sonnet" and at_least_5_5:
        return "between_tools"
    return "disabled"


def _resolve_bedrock_effort_input(reasoning_effort: str | None, config: dict[str, Any]) -> str:
    """Normalize UI effort for Bedrock, flooring explicit ``none`` to low.

    Matches the platform-wide policy in ``_reasoning_effort_kwargs``: the
    model's own default fills in for a missing effort, and ``none`` is no
    longer offered in the UI and must not fully disable reasoning when the
    model is flagged ``isReasoning``.
    """
    effort_input = (
        reasoning_effort
        or model_custom_reasoning_effort(config)
        or model_default_reasoning_effort(config)
        or DEFAULT_REASONING_EFFORT
    )
    if effort_input == "none" and not config.get("allowDisabledReasoning"):
        return REASONING_MANDATORY_FALLBACK_EFFORT
    return effort_input


def _bedrock_additional_model_request_fields(
    reasoning_effort: str | None,
    config: dict[str, Any],
    *,
    provider_in_bedrock: str,
    model_name: str | None,
) -> Dict[str, Any]:
    """Build Converse ``additional_model_request_fields`` for Bedrock reasoning.

    Provider shapes differ (OpenAI ``reasoning_effort``, Anthropic ``thinking``,
    Nova ``reasoningConfig``). DeepSeek R1 always reasons and rejects any
    reasoning request fields.
    """
    if not config.get("isReasoning"):
        return {}

    if _bedrock_is_deepseek_r1(model_name):
        return {}

    custom = None if reasoning_effort else model_custom_reasoning_effort(config)

    def mapped(efforts: Mapping[str, str]) -> str:
        return custom or efforts.get(effort_input, effort_input)

    effort_input = _resolve_bedrock_effort_input(reasoning_effort, config)
    provider = (provider_in_bedrock or "").lower()

    if _bedrock_is_openai(provider, model_name):
        if _bedrock_is_gpt_oss(model_name):
            effort = mapped(_BEDROCK_GPT_OSS_EFFORT_MAP)
            return {"reasoning_effort": effort}
        # GPT-5.x / GPT-6 take the Responses-style nested object and reject a
        # flat ``reasoning_effort`` with 400 unknown_parameter.
        return {"reasoning": {"effort": effort_input}}

    if provider == LLMProvider.ANTHROPIC.value or (
        model_name and ("claude" in model_name.lower() or "anthropic" in model_name.lower())
    ):
        if effort_input == "none":
            off = _claude_thinking_off(model_name)
            if off == "omit":
                return {}
            if off != "lowest":
                return {"thinking": {"type": off}}
            effort_input = "low"
        if _bedrock_anthropic_uses_adaptive_thinking(model_name):
            effort = mapped(_ANTHROPIC_EFFORT_MAP)
            return {
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": effort},
            }
        budget = _BEDROCK_ANTHROPIC_THINKING_BUDGETS.get(
            effort_input, _BEDROCK_ANTHROPIC_THINKING_BUDGETS["high"]
        )
        budget = max(budget, _BEDROCK_MIN_THINKING_BUDGET_TOKENS)
        return {
            "thinking": {
                "type": "enabled",
                "budget_tokens": budget,
            },
        }

    if _bedrock_is_nova_2(model_name):
        if effort_input == "none":
            return {}
        effort = mapped(_BEDROCK_NOVA_EFFORT_MAP)
        return {
            "reasoningConfig": {
                "type": "enabled",
                "maxReasoningEffort": effort,
            },
        }

    return {}


def _bedrock_max_tokens_for_thinking(
    model_name: str | None,
    thinking: dict[str, Any] | None,
) -> int:
    """max_tokens for Bedrock Converse, with budget_tokens < max_tokens.

    AWS and Anthropic require ``1024 <= budget_tokens < max_tokens`` when
    ``thinking.type`` is ``enabled``. Unrecognised Claude IDs fall back to
    4096, which collides with the high/max thinking budgets, so those
    requests are lifted to at least the modern Claude output floor.
    """
    max_tokens = _get_anthropic_max_tokens(model_name or "")
    if not isinstance(thinking, dict) or thinking.get("type") != "enabled":
        return max_tokens
    budget = thinking.get("budget_tokens")
    if not isinstance(budget, int):
        return max_tokens
    if max_tokens > budget:
        return max_tokens
    return max(
        MAX_OUTPUT_TOKENS_CLAUDE_MODERN,
        budget + _BEDROCK_THINKING_OUTPUT_RESERVE_TOKENS,
    )


def _bedrock_temperature(
    configuration: dict[str, Any],
    *,
    provider_in_bedrock: str,
    model_name: str | None,
    additional_fields: dict[str, Any],
) -> float | None:
    """Return Converse temperature, or ``None`` when the param must be omitted.

    Rules (AWS / Anthropic / Nova / OpenAI):
    - Claude models that dropped sampling params → omit.
    - Claude with thinking / adaptive thinking enabled → omit (non-1 values 400).
    - Nova 2 with ``maxReasoningEffort=high`` → omit (also forbids maxTokens).
    - GPT-5.x / GPT-6 on Bedrock Converse reject temperature at any value
      (including 1) → omit.
    - Otherwise use configured temperature (default 0.2). Never force 1 for
      Bedrock OpenAI gpt-oss (unlike direct OpenAI gpt-5.x).
    """
    provider = (provider_in_bedrock or "").lower()
    is_anthropic = provider == LLMProvider.ANTHROPIC.value or (
        model_name is not None
        and ("claude" in model_name.lower() or "anthropic" in model_name.lower())
    )

    if bedrock_is_openai_gpt(model_name):
        return None

    if is_anthropic and not _anthropic_supports_sampling_params(model_name):
        return None

    thinking = additional_fields.get("thinking")
    if is_anthropic and isinstance(thinking, dict) and thinking.get("type") in (
        "enabled",
        "adaptive",
    ):
        return None

    reasoning_config = additional_fields.get("reasoningConfig")
    if (
        isinstance(reasoning_config, dict)
        and reasoning_config.get("type") == "enabled"
        and reasoning_config.get("maxReasoningEffort") == "high"
    ):
        return None

    return configuration.get("temperature", 0.2)


def _detect_bedrock_provider(model_name: str | None) -> str:
    """Infer the Bedrock foundation-model provider from a model id.

    Falls back to Anthropic when the id says nothing recognizable; use
    `_identify_bedrock_provider` when the difference between "it is Anthropic"
    and "cannot tell" matters.
    """
    return _identify_bedrock_provider(model_name) or LLMProvider.ANTHROPIC.value


def _identify_bedrock_provider(model_name: str | None) -> str | None:
    """The provider a Bedrock model id names, or None when it names none.

    Bedrock ids namespace their provider (`global.amazon.nova-2-lite-v1:0`,
    `anthropic.claude-...`), so when this is confident it is authoritative --
    more so than a value picked from a dropdown.
    """
    if not model_name:
        return None

    lowered = model_name.lower()
    if "mistral" in lowered:
        return LLMProvider.MISTRAL.value
    if "claude" in lowered or "anthropic" in lowered:
        return LLMProvider.ANTHROPIC.value
    if "openai" in lowered or "gpt-oss" in lowered or _BEDROCK_OPENAI_GPT_RE.search(lowered):
        return "openai"
    if "llama" in lowered or "meta" in lowered:
        return "meta"
    if "deepseek" in lowered:
        return "deepseek"
    if "titan" in lowered or "amazon" in lowered or "nova" in lowered:
        return "amazon"
    if "cohere" in lowered:
        return "cohere"
    if "ai21" in lowered or "jamba" in lowered:
        return "ai21"
    if "qwen" in lowered:
        return "qwen"
    return None


def bedrock_provider_mismatch(configured: str | None, model_name: str | None) -> str | None:
    """The provider a Bedrock model id names, when it contradicts `configured`.

    `None` means there is nothing to report: the two agree, the id names no
    provider, or none was configured.
    """
    identified = _identify_bedrock_provider(model_name)
    if not identified or not configured:
        return None
    configured_key = configured.strip().lower()
    if configured_key in ("", "other"):
        return None
    return identified if identified != configured_key else None


def resolve_bedrock_provider(configured: str | None, model_name: str | None) -> str:
    """Which foundation-model provider to build the request for.

    The model id wins over a configured value that contradicts it. Bedrock ids
    namespace their provider (`global.amazon.nova-2-lite-v1:0`), so a mismatch
    is a mis-set dropdown, not an intent -- and honouring it sends Anthropic's
    `thinking` block to a Nova model, which Bedrock rejects with "extraneous
    key [thinking] is not permitted": an error that names neither the setting
    at fault nor the model it was set on.
    """
    identified = bedrock_provider_mismatch(configured, model_name)
    if identified:
        logger.warning(
            "Bedrock provider is set to %r but the model id names %r (%s); "
            "using %r. Correct the provider on this model to silence this.",
            configured, identified, model_name, identified,
        )
        return identified
    return configured or _detect_bedrock_provider(model_name)


# Retries the SDK client of an indexing call makes on its own. Indexing sends paid requests that the gateways
# (``LLMGateway``, ``EmbeddingGateway``) repeat under one policy, so an SDK that also retried would multiply the
# sends of one logical call. Every indexing call site passes this to its model factory.
INDEXING_SDK_RETRIES = 0

# Providers whose wrapper counts the first request as an attempt: "no retries" is one attempt.
_SDK_ATTEMPT_COUNTING_PROVIDERS = frozenset({LLMProvider.GEMINI.value, LLMProvider.VERTEX_AI.value})
# Providers whose client has no retry layer of its own to switch off.
_SDK_NO_RETRY_LAYER_PROVIDERS = frozenset({LLMProvider.OLLAMA.value})


def _sdk_retry_kwargs(provider: str, sdk_retries: int | None) -> dict[str, Any]:
    """The kwarg that gives a chat model's SDK client ``sdk_retries`` retries; empty when the caller keeps the SDK's own
    default (``None``) or the client has no retry layer. Bedrock's retries live in its botocore config instead
    (``_bedrock_client_config``), and Cohere's in the HTTP client (``_limit_cohere_retries``)."""
    if sdk_retries is None or provider in _SDK_NO_RETRY_LAYER_PROVIDERS:
        return {}
    if sdk_retries < 0:
        raise ValueError(f"sdk_retries must be >= 0, got {sdk_retries}")
    if provider in _SDK_ATTEMPT_COUNTING_PROVIDERS:
        return {"max_retries": sdk_retries + 1}
    return {"max_retries": sdk_retries}


def _limit_cohere_retries(model: _SdkModel, sdk_retries: int | None) -> _SdkModel:
    """Cohere's SDK retries 408, 429 and 5xx twice per request unless the request says otherwise, and its LangChain
    wrapper has no field for it: default the ``max_retries`` request option of both HTTP clients."""
    if sdk_retries is None:
        return model
    for name in ("client", "async_client"):
        sdk_client = getattr(model, name, None)
        wrapper = getattr(sdk_client, "_client_wrapper", None)
        http = getattr(wrapper, "httpx_client", None)
        if http is None:
            continue
        for method in ("request", "stream"):
            inner = getattr(http, method, None)
            if inner is None:
                continue

            def limited(*args: Any, _inner: Any = inner, request_options: Any = None, **kwargs: Any) -> Any:  # noqa: ANN401
                options = dict(request_options or {})
                options.setdefault("max_retries", sdk_retries)
                return _inner(*args, request_options=options, **kwargs)

            setattr(http, method, limited)
    return model


def get_generator_model(
    provider: str,
    config: dict[str, Any],
    model_name: str | None = None,
    reasoning_effort: str | None = None,
    sdk_retries: int | None = None,
) -> BaseChatModel:
    """Build the chat model of a configured provider. ``sdk_retries`` is how many times its SDK client repeats a failed
    request on its own (``None``: the SDK's default; indexing call sites pass ``INDEXING_SDK_RETRIES``)."""
    model = _get_generator_model_impl(provider, config, model_name, reasoning_effort, sdk_retries)
    return _decorate_chat_model(model, provider, model_name, config)


def _get_generator_model_impl(
    provider: str,
    config: dict[str, Any],
    model_name: str | None = None,
    reasoning_effort: str | None = None,
    sdk_retries: int | None = None,
) -> BaseChatModel:
    configuration = config['configuration']
    require_allowed_endpoint(configuration.get("endpoint"))
    is_default = config.get("isDefault")
    configured_model = configuration.get("model")
    if not configured_model:
        raise ValueError(f"Provider '{provider}' configuration is missing a 'model' name.")
    model_names = iter_model_names(configuration)
    if not model_names:
        raise ValueError(f"Provider '{provider}' configuration has an empty 'model' field.")

    if model_name is None:
        model_name = model_names[0]
    elif not is_default and model_name not in model_names:
        raise ValueError(f"Model name {model_name} not found in {configured_model}")
    configuration = vetted_model_configuration(provider, configuration, config)

    # Resolved once per call from the process-wide learned-facts snapshot
    # (see `app/utils/llm_api_mode_store.py`) and threaded explicitly into
    # every `_reasoning_effort_kwargs()` call below, so that function stays
    # a pure, synchronously-testable computation with no knowledge of the
    # store. `None` (store not yet loaded, or nothing learned for this
    # model) falls through to today's name/host heuristic unchanged.
    api_mode_store = get_llm_api_mode_store()
    api_mode = api_mode_store.get(config.get("modelKey"), model_name) if api_mode_store else None

    logger.debug(
        f"Getting generator model: provider={provider}, model_name={model_name}, "
        f"reasoning_effort={reasoning_effort}, api_mode={api_mode}"
    )

    DEFAULT_LLM_TIMEOUT = DEFAULT_LLM_TIMEOUT_S
    retries = _sdk_retry_kwargs(provider, sdk_retries)
    if provider == LLMProvider.ANTHROPIC.value:
        from langchain_anthropic import ChatAnthropic

        max_tokens = _get_anthropic_max_tokens(model_name)
        anthropic_kwargs: Dict[str, Any] = dict(
            model=model_name,
            timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
            max_retries=2,
            api_key=configuration["apiKey"],
            max_tokens=max_tokens,
        )
        if _anthropic_supports_sampling_params(model_name):
            anthropic_kwargs["temperature"] = 0.2
        anthropic_kwargs.update(retries)
        anthropic_kwargs.update(
            _reasoning_effort_kwargs(
                reasoning_effort, config, provider=provider, model_name=model_name, api_mode=api_mode,
            )
        )
        if "thinking" in anthropic_kwargs:
            # Anthropic rejects a non-default temperature while thinking is on.
            anthropic_kwargs.pop("temperature", None)
        return ChatAnthropic(**anthropic_kwargs)

    elif provider == LLMProvider.AWS_BEDROCK.value:
        from langchain_aws import ChatBedrockConverse

        # Determine the actual provider based on model name if not explicitly set
        provider_in_bedrock = configuration.get("provider")

        # Handle custom provider (when user selects "other")
        if provider_in_bedrock == "other":
            custom_provider = configuration.get("customProvider")
            if custom_provider:
                provider_in_bedrock = custom_provider
                logger.info(f"Using custom provider: {provider_in_bedrock}")
            else:
                # Fall back to auto-detection if custom provider is not provided
                provider_in_bedrock = None

        provider_in_bedrock = resolve_bedrock_provider(provider_in_bedrock, model_name)

        logger.info(f"Provider in Bedrock: {provider_in_bedrock} for model: {model_name}")

        additional_fields = _bedrock_additional_model_request_fields(
            reasoning_effort,
            config,
            provider_in_bedrock=provider_in_bedrock,
            model_name=model_name,
        )
        temperature = _bedrock_temperature(
            configuration,
            provider_in_bedrock=provider_in_bedrock,
            model_name=model_name,
            additional_fields=additional_fields,
        )

        allow_ambient = _ambient_cloud_credentials_allowed(config)
        bedrock_client = _create_bedrock_client(configuration, allow_ambient=allow_ambient, sdk_retries=sdk_retries)
        # Without this, langchain_aws builds its own control-plane client from the
        # default credential chain to resolve inference profiles.
        bedrock_control_client = _create_bedrock_client(
            configuration, allow_ambient=allow_ambient, service_name="bedrock", sdk_retries=sdk_retries,
        )

        bedrock_kwargs: Dict[str, Any] = dict(
            model_id=model_name,
            client=bedrock_client,
            bedrock_client=bedrock_control_client,
            region_name=bedrock_region(configuration),
            provider=provider_in_bedrock,
        )
        if additional_fields:
            bedrock_kwargs["additional_model_request_fields"] = additional_fields

        # Anthropic needs an explicit max_tokens on Converse. Any path that
        # emits a thinking block must set it too (budget_tokens < max_tokens).
        # Nova 2 with maxReasoningEffort=high forbids maxTokens — skip then.
        thinking = additional_fields.get("thinking")
        nova_high = (
            isinstance(additional_fields.get("reasoningConfig"), dict)
            and additional_fields["reasoningConfig"].get("maxReasoningEffort") == "high"
        )
        if not nova_high and (
            isinstance(thinking, dict)
            or provider_in_bedrock == LLMProvider.ANTHROPIC.value
        ):
            bedrock_kwargs["max_tokens"] = _bedrock_max_tokens_for_thinking(
                model_name, thinking if isinstance(thinking, dict) else None
            )

        if temperature is not None:
            bedrock_kwargs["temperature"] = temperature

        return ChatBedrockConverse(**bedrock_kwargs)
    elif provider == LLMProvider.AZURE_AI.value:
        from langchain_anthropic import ChatAnthropic
        from langchain_openai import ChatOpenAI

        temperature = _default_temperature(configuration, config, model_name, provider=provider)

        is_claude_model = "claude" in model_name
        if is_claude_model:
            max_tokens = _get_anthropic_max_tokens(model_name)
            azure_claude_kwargs: Dict[str, Any] = dict(
                model=model_name,
                base_url=configuration.get("endpoint"),
                timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
                api_key=configuration.get("apiKey"),
                max_tokens=configuration.get("maxTokens", max_tokens),
            )
            azure_claude_kwargs.update(retries)
            if _anthropic_supports_sampling_params(model_name):
                azure_claude_kwargs["temperature"] = temperature
            azure_claude_kwargs.update(
                _reasoning_effort_kwargs(
                    reasoning_effort, config, provider=LLMProvider.ANTHROPIC.value,
                    model_name=model_name, api_mode=api_mode,
                )
            )
            if "thinking" in azure_claude_kwargs:
                azure_claude_kwargs.pop("temperature", None)
            return _guard_clients(ChatAnthropic(**azure_claude_kwargs), _OWN_CLIENTS, configuration.get("endpoint"))
        else:
            azure_ai_openai_kwargs: Dict[str, Any] = dict(
                model=model_name,
                temperature=temperature,
                timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
                api_key=configuration.get("apiKey"),
                base_url=configuration.get("endpoint"),
                stream_usage=True,  # Enable token usage tracking for Opik
            )
            # `provider` here (not `LLMProvider.OPENAI.value`) matters: Azure
            # AI Foundry also hosts non-OpenAI models (Llama, Mistral,
            # DeepSeek, ...) under `isReasoning=True`, and those have no
            # `/v1/responses` endpoint at all. Passing the real `azureAI`
            # provider keeps it in `_OPENAI_FAMILY` (so effort-value mapping
            # is unchanged) while taking it out of the unconditional
            # `_RESPONSES_API_PROVIDERS` set — only an actual gpt-5.x model
            # name or an `api.openai.com` base_url still routes it through
            # the Responses API.
            azure_ai_openai_kwargs.update(retries)
            azure_ai_openai_kwargs.update(
                _reasoning_effort_kwargs(
                    reasoning_effort, config, provider=provider,
                    base_url=configuration.get("endpoint"), model_name=model_name, api_mode=api_mode,
                )
            )
            return _guard_clients(ChatOpenAI(**azure_ai_openai_kwargs), _OPENAI_ROOT_CLIENTS, configuration.get("endpoint"))

    elif provider == LLMProvider.AZURE_OPENAI.value:
        from langchain_openai import AzureChatOpenAI

        temperature = _default_temperature(configuration, config, model_name, provider=provider)
        azure_openai_kwargs: Dict[str, Any] = dict(
            **_azure_openai_auth_kwargs(configuration),
            azure_endpoint=configuration["endpoint"],
            api_version=AzureOpenAILLM.AZURE_OPENAI_VERSION.value,
            temperature=temperature,
            timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
            azure_deployment=configuration["deploymentName"],
            stream_usage=True,
        )
        azure_openai_kwargs.update(retries)
        azure_openai_kwargs.update(
            _reasoning_effort_kwargs(
                reasoning_effort, config, provider=provider, model_name=model_name, api_mode=api_mode,
            )
        )
        model = _send_only_own_azure_credentials(
            AzureChatOpenAI(**azure_openai_kwargs), _OPENAI_ROOT_CLIENTS, azure_openai_kwargs.get("api_key", ""),
        )
        return _guard_clients(model, _OPENAI_ROOT_CLIENTS, configuration.get("endpoint"))

    elif provider == LLMProvider.COHERE.value:
        from langchain_cohere import ChatCohere
        return _limit_cohere_retries(ChatCohere(
                model=model_name,
                temperature=0.2,
                timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
                cohere_api_key=configuration["apiKey"],
            ), sdk_retries)
    elif provider == LLMProvider.FIREWORKS.value:
        from langchain_fireworks import ChatFireworks

        fireworks_kwargs: Dict[str, Any] = dict(
            model=model_name,
            temperature=0.2,
            timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
            api_key=configuration["apiKey"],
        )
        fireworks_kwargs.update(retries)
        fireworks_kwargs.update(
            _reasoning_effort_kwargs(
                reasoning_effort, config, provider=provider, model_name=model_name, api_mode=api_mode,
            )
        )
        return ChatFireworks(**fireworks_kwargs)

    elif provider == LLMProvider.GEMINI.value:
        from langchain_google_genai import ChatGoogleGenerativeAI

        gemini_llm_kwargs: Dict[str, Any] = dict(
            model=model_name,
            temperature=0.2,
            max_tokens=None,
            timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
            max_retries=2,
            google_api_key=configuration["apiKey"],
        )
        gemini_llm_kwargs.update(retries)
        gemini_llm_kwargs.update(
            _reasoning_effort_kwargs(
                reasoning_effort, config, provider=provider, model_name=model_name, api_mode=api_mode,
            )
        )
        return ChatGoogleGenerativeAI(**gemini_llm_kwargs)

    elif provider == LLMProvider.GROQ.value:
        from langchain_groq import ChatGroq

        return ChatGroq(
                model=model_name,
                temperature=0.2,
                timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
                api_key=configuration["apiKey"],
                **retries,
            )

    elif provider == LLMProvider.MINIMAX.value:
        from langchain_openai import ChatOpenAI

        # MiniMax temperature must be in (0.0, 1.0]
        temperature = max(0.01, min(1.0, configuration.get("temperature", 0.2)))
        minimax_kwargs: Dict[str, Any] = dict(
            model=model_name,
            temperature=temperature,
            timeout=DEFAULT_LLM_TIMEOUT,
            api_key=configuration["apiKey"],
            base_url="https://api.minimax.io/v1",
            stream_usage=True,
        )
        minimax_kwargs.update(retries)
        minimax_kwargs.update(
            _reasoning_effort_kwargs(
                reasoning_effort, config, provider=provider, model_name=model_name, api_mode=api_mode,
            )
        )
        return ChatOpenAI(**minimax_kwargs)

    elif provider == LLMProvider.MISTRAL.value:
        from langchain_mistralai import ChatMistralAI

        return ChatMistralAI(
                model=model_name,
                temperature=0.2,
                timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
                api_key=configuration["apiKey"],
                **retries,
            )

    elif provider == LLMProvider.OLLAMA.value:
        from langchain_ollama import ChatOllama

        context_length = config.get("contextLength")
        # Non-reasoning models keep `reasoning=False` (the historical default)
        # so <think> tags never leak into their output; reasoning-capable
        # models get Ollama's native `think` level via `_reasoning_effort_kwargs`.
        reasoning_kwarg = _reasoning_effort_kwargs(
            reasoning_effort, config, provider=provider, model_name=model_name, api_mode=api_mode,
        )
        ollama_kwargs: Dict[str, Any] = dict(
            model=model_name,
            temperature=configuration.get("temperature", 0.2),
            timeout=DEFAULT_LLM_TIMEOUT,
            base_url=configuration.get('endpoint', os.getenv("OLLAMA_API_URL", "http://localhost:11434")),
            reasoning=reasoning_kwarg.get("reasoning", False),
            # repeat_penalty=1.0 prevents Ollama's default >1.0 from corrupting
            # tool-call JSON (legitimate calls repeat tokens intentionally).
            repeat_penalty=1.0,
            top_p=1.0,
            client_kwargs=_ollama_client_kwargs(configuration),
        )
        if context_length:
            ollama_kwargs["num_ctx"] = int(context_length)
        return _guard_clients(ChatOllama(**ollama_kwargs), _OWN_CLIENTS, ollama_kwargs["base_url"])

    elif provider == LLMProvider.OPENAI.value:
        from langchain_openai import ChatOpenAI

        temperature = _default_temperature(configuration, config, model_name, provider=provider)
        openai_endpoint = (configuration.get("endpoint") or "").strip() or None
        openai_kwargs: Dict[str, Any] = dict(
            model=model_name,
            temperature=temperature,
            timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
            api_key=configuration["apiKey"],
            organization=configuration.get("organizationId"),
            stream_usage=True,  # Enable token usage tracking for Opik
        )
        if openai_endpoint:
            openai_kwargs["base_url"] = openai_endpoint
        openai_kwargs.update(retries)
        openai_kwargs.update(
            _reasoning_effort_kwargs(
                reasoning_effort, config, provider=provider, base_url=openai_endpoint,
                model_name=model_name, api_mode=api_mode,
            )
        )
        if openai_endpoint:
            return _guard_clients(
                ChatOpenAI(**openai_kwargs), _OPENAI_ROOT_CLIENTS, openai_endpoint,
            )
        return ChatOpenAI(**openai_kwargs)

    elif provider == LLMProvider.XAI.value:
        from langchain_xai import ChatXAI

        xai_kwargs: Dict[str, Any] = dict(
            model=model_name,
            temperature=0.2,
            timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
            api_key=configuration["apiKey"],
        )
        xai_kwargs.update(retries)
        xai_kwargs.update(
            _reasoning_effort_kwargs(
                reasoning_effort, config, provider=provider, model_name=model_name, api_mode=api_mode,
            )
        )
        return ChatXAI(**xai_kwargs)

    elif provider == LLMProvider.TOGETHER.value:
        from app.utils.custom_chat_model import ChatTogether

        return _guard_clients(ChatTogether(
                model=model_name,
                temperature=0.2,
                timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
                api_key=configuration["apiKey"],
                base_url=configuration["endpoint"],
                **retries,
            ), _OPENAI_ROOT_CLIENTS + _OPENAI_RESOURCE_CLIENTS, configuration["endpoint"])  # it builds a client for each

    elif provider == LLMProvider.OPENAI_COMPATIBLE.value:
        from langchain_openai import ChatOpenAI
        openai_compat_kwargs: Dict[str, Any] = dict(
            model=model_name,
            temperature=None if gateway_omits_temperature(model_name) else _default_temperature(
                configuration, config, model_name, provider=provider,
            ),
            timeout=DEFAULT_LLM_TIMEOUT,  # 6 minute timeout
            api_key=configuration["apiKey"],
            base_url=configuration["endpoint"],
            stream_usage=True,  # Enable token usage tracking for Opik
        )
        openai_compat_kwargs.update(retries)
        openai_compat_kwargs.update(_reasoning_effort_kwargs(
            reasoning_effort, config, provider=provider,
            base_url=configuration["endpoint"], model_name=model_name, api_mode=api_mode,
        ))
        if _is_local_entry(provider, config):
            # Keeps the thinking a local server streams, so it reaches the chat as reasoning.
            from app.utils.local_chat_model import ChatOpenAI
        return _guard_clients(ChatOpenAI(**openai_compat_kwargs), _OPENAI_ROOT_CLIENTS, configuration.get("endpoint"))

    elif provider == LLMProvider.LM_STUDIO.value:
        from langchain_openai import ChatOpenAI
        temperature = _default_temperature(configuration, config, model_name, provider=provider)
        lm_studio_kwargs: Dict[str, Any] = dict(
            model=model_name,
            temperature=temperature,
            timeout=DEFAULT_LLM_TIMEOUT,
            api_key=configuration.get("apiKey") or "lm-studio",
            base_url=configuration["endpoint"],
            stream_usage=True,
        )
        lm_studio_kwargs.update(retries)
        lm_studio_kwargs.update(_reasoning_effort_kwargs(
            reasoning_effort, config, provider=provider,
            base_url=configuration["endpoint"], model_name=model_name, api_mode=api_mode,
        ))
        return _guard_clients(ChatOpenAI(**lm_studio_kwargs), _OPENAI_ROOT_CLIENTS, configuration.get("endpoint"))

    elif provider == LLMProvider.LITELLM_PROXY.value:
        from langchain_openai import ChatOpenAI
        litellm_proxy_kwargs: Dict[str, Any] = dict(
            model=model_name,
            temperature=None if gateway_omits_temperature(model_name) else _default_temperature(
                configuration, config, model_name, provider=provider,
            ),
            timeout=DEFAULT_LLM_TIMEOUT,
            api_key=configuration.get("apiKey"),
            base_url=configuration["endpoint"],
            stream_usage=True,
        )
        litellm_proxy_kwargs.update(retries)
        litellm_proxy_kwargs.update(_reasoning_effort_kwargs(
            reasoning_effort, config, provider=provider,
            base_url=configuration["endpoint"], model_name=model_name, api_mode=api_mode,
        ))
        return _guard_clients(ChatOpenAI(**litellm_proxy_kwargs), _OPENAI_ROOT_CLIENTS, configuration.get("endpoint"))

    elif provider == LLMProvider.OPENROUTER.value:
        from langchain_openai import ChatOpenAI

        openrouter_kwargs: Dict[str, Any] = dict(
            model=model_name,
            temperature=None if gateway_omits_temperature(model_name) else _default_temperature(
                configuration, config, model_name, provider=provider,
            ),
            timeout=DEFAULT_LLM_TIMEOUT,
            api_key=configuration["apiKey"],
            base_url=OPENROUTER_BASE_URL,
            stream_usage=True,
        )
        openrouter_kwargs.update(retries)
        openrouter_kwargs.update(_reasoning_effort_kwargs(
            reasoning_effort, config, provider=provider,
            base_url=OPENROUTER_BASE_URL, model_name=model_name, api_mode=api_mode,
        ))
        return ChatOpenAI(**openrouter_kwargs)

    elif provider == LLMProvider.ATLASCLOUD.value:
        from langchain_openai import ChatOpenAI

        temperature = _default_temperature(configuration, config, model_name, provider=provider)
        atlascloud_kwargs: Dict[str, Any] = dict(
            model=model_name,
            temperature=temperature,
            timeout=DEFAULT_LLM_TIMEOUT,
            api_key=configuration["apiKey"],
            base_url=ATLASCLOUD_BASE_URL,
            stream_usage=True,
        )
        atlascloud_kwargs.update(_reasoning_effort_kwargs(
            reasoning_effort, config, provider=provider,
            base_url=ATLASCLOUD_BASE_URL, model_name=model_name, api_mode=api_mode,
        ))
        return ChatOpenAI(**atlascloud_kwargs)

    elif provider == LLMProvider.VERTEX_AI.value:
        from langchain_google_genai import ChatGoogleGenerativeAI

        creds = _vertex_credentials(configuration)
        project = configuration["project"]
        temperature = _default_temperature(configuration, config, model_name, provider=provider)
        vertex_llm_kwargs: Dict[str, Any] = dict(
            model=model_name,
            project=project,
            location=_vertex_location(configuration),
            credentials=creds,
            temperature=temperature,
            max_tokens=MAX_OUTPUT_TOKENS,
            timeout=DEFAULT_LLM_TIMEOUT,
            max_retries=2,
        )
        vertex_llm_kwargs.update(retries)
        vertex_llm_kwargs.update(
            _reasoning_effort_kwargs(
                reasoning_effort, config, provider=provider, model_name=model_name, api_mode=api_mode,
            )
        )
        # Gemini counts thinking as output, so a budget needs room on top of the answer's.
        vertex_llm_kwargs["max_tokens"] += vertex_llm_kwargs.get("thinking_budget", 0)
        return ChatGoogleGenerativeAI(**vertex_llm_kwargs)

    raise ValueError(f"Unsupported provider type: {provider}")


async def get_generator_model_async(
    provider: str,
    config: dict[str, Any],
    model_name: str | None = None,
    reasoning_effort: str | None = None,
    sdk_retries: int | None = None,
) -> BaseChatModel:
    """Async-safe wrapper around :func:`get_generator_model`.

    Most providers construct their LangChain model object with no I/O, so they
    run inline.  AWS Bedrock is one exception: ``_create_bedrock_client`` may
    hit the EC2 IMDS or ECS task-role metadata endpoint to resolve credentials
    when no explicit keys are supplied, which would block the event loop. A
    Vertex AI model signing in with this server's identity is the other.
    """
    if provider == LLMProvider.AWS_BEDROCK.value or (
        provider == LLMProvider.VERTEX_AI.value
        and uses_server_identity(provider, config.get("configuration") or {})
    ):
        return await asyncio.to_thread(
            get_generator_model, provider, config, model_name, reasoning_effort, sdk_retries
        )
    return get_generator_model(provider, config, model_name, reasoning_effort, sdk_retries)


# ---------------------------------------------------------------------------
# Image generation
# ---------------------------------------------------------------------------
# Generous for a generated image; stops a provider-chosen URL from streaming without end.
_MAX_PROVIDER_IMAGE_BYTES = 50 * 1024 * 1024


async def _download_provider_image(url: str) -> bytes:
    """Fetch an image a provider returned as a URL. The URL is the provider's to choose,
    so it is held to the same address policy as the endpoint it came from."""
    require_allowed_endpoint(url)
    if private_addresses_blocked():
        from app.utils.public_http import PublicFetchLimits, PublicUrlFetcher

        response = await PublicUrlFetcher().get(
            url, PublicFetchLimits(max_bytes=_MAX_PROVIDER_IMAGE_BYTES, timeout_s=60.0)
        )
        if response.status_code >= 400:
            raise ValueError(f"Image URL answered {response.status_code}")
        return response.content

    async with guarded_async_client(url, timeout=60.0) as http_client:
        resp = await http_client.get(url)
        resp.raise_for_status()
        return resp.content



# OpenAI Images API supports a restricted size vocabulary. Requests with any
# other value return HTTP 400. We map commonly-requested sizes to the nearest
# supported one.
_OPENAI_SUPPORTED_SIZES = {"1024x1024", "1024x1536", "1536x1024", "auto"}

# Map "WxH" → Imagen aspect_ratio enum values.
_IMAGEN_ASPECT_RATIOS = {
    "1024x1024": "1:1",
    "1024x1792": "9:16",
    "1792x1024": "16:9",
    "1536x1024": "3:2",
    "1024x1536": "2:3",
}


def _normalize_openai_size(size: str) -> str:
    if size in _OPENAI_SUPPORTED_SIZES:
        return size
    # Map the common portrait/landscape aliases used by our tool schema onto
    # the supported OpenAI sizes.
    aliases = {
        "1024x1792": "1024x1536",
        "1792x1024": "1536x1024",
    }
    return aliases.get(size, "1024x1024")


def _size_to_aspect_ratio(size: str) -> str:
    return _IMAGEN_ASPECT_RATIOS.get(size, "1:1")


class ImageGenerationAdapter:
    """Thin wrapper around a provider SDK that returns raw PNG bytes.

    Concrete subclasses implement :meth:`generate` and, where the provider
    supports it, :meth:`edit`. Callers should treat the adapter as an opaque
    handle obtained from :func:`get_image_generation_model`.
    """

    identity_forwarding: Mapping[str, Any] | None = None
    # (model type, provider, model entry), set by the factory: the AI mode's guards for its clients.
    ai_mode_entry: tuple[str, str, Mapping[str, Any]] | None = None

    provider: str
    model: str

    async def generate(
        self,
        prompt: str,
        *,
        size: str = "1024x1024",
        n: int = 1,
    ) -> list[bytes]:
        raise NotImplementedError

    async def edit(
        self,
        prompt: str,
        *,
        input_image: bytes,
        size: str = "1024x1024",
        n: int = 1,
    ) -> list[bytes]:
        """Edit/update ``input_image`` per ``prompt``. Providers without a
        native image-edit API raise ``NotImplementedError`` so callers can
        surface a clear, provider-specific error instead of silently
        falling back to text-to-image generation."""
        raise NotImplementedError(
            f"The '{self.provider}' image provider does not support editing "
            "existing images."
        )


class _OpenAIImageAdapter(ImageGenerationAdapter):
    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        organization: str | None = None,
        base_url: str | None = None,
        provider_override: str | None = None,
    ) -> None:
        self.provider = provider_override or ImageGenerationProvider.OPENAI.value
        self.model = model
        self._api_key = api_key
        self._organization = organization
        self._base_url = base_url or None

    async def generate(
        self,
        prompt: str,
        *,
        size: str = "1024x1024",
        n: int = 1,
    ) -> list[bytes]:
        import base64

        from openai import AsyncOpenAI

        client_kwargs: dict[str, Any] = {
            "api_key": self._api_key,
            "organization": self._organization,
        }
        client_kwargs.update(_media_client_kwargs(self._base_url, self.identity_forwarding, self.ai_mode_entry))
        client = AsyncOpenAI(**client_kwargs)

        # The ``response_format`` parameter is **only** accepted by DALL-E
        # models; ``gpt-image-*`` rejects it with HTTP 400 ("Unknown parameter:
        # 'response_format'"). DALL-E defaults to returning URLs, so we
        # explicitly ask for base64 there. ``gpt-image-*`` always returns
        # base64 so no hint is needed.
        request_kwargs: dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "size": _normalize_openai_size(size),
            "n": n,
        }
        if self.model.startswith("dall-e"):
            request_kwargs["response_format"] = "b64_json"

        try:
            response = await client.images.generate(**request_kwargs)
        finally:
            await client.close()

        images: list[bytes] = []
        for item in response.data or []:
            b64 = getattr(item, "b64_json", None)
            if b64:
                images.append(base64.b64decode(b64))
                continue
            # Fallback: if the provider returned a URL instead of base64
            # (e.g. DALL-E without response_format, or a future model default),
            # download it so the caller still gets raw bytes.
            url = getattr(item, "url", None)
            if url:
                try:
                    images.append(await _download_provider_image(url))
                except Exception:
                    logger.exception(
                        "Failed to download OpenAI image URL fallback"
                    )
        return images

    async def edit(
        self,
        prompt: str,
        *,
        input_image: bytes,
        size: str = "1024x1024",
        n: int = 1,
    ) -> list[bytes]:
        """Edit ``input_image`` via ``POST /v1/images/edits``.

        DALL-E 2 is the only legacy model that supports this endpoint;
        ``gpt-image-*`` (and any LiteLLM-proxied equivalent) supports it
        natively too. ``response_format`` is DALL-E-only, same restriction
        as :meth:`generate`.
        """
        import base64
        import io

        from openai import AsyncOpenAI

        client_kwargs: dict[str, Any] = {
            "api_key": self._api_key,
            "organization": self._organization,
        }
        client_kwargs.update(_media_client_kwargs(self._base_url, self.identity_forwarding, self.ai_mode_entry))
        client = AsyncOpenAI(**client_kwargs)

        image_file = io.BytesIO(input_image)
        image_file.name = "input.png"

        request_kwargs: dict[str, Any] = {
            "model": self.model,
            "image": image_file,
            "prompt": prompt,
            "size": _normalize_openai_size(size),
            "n": n,
        }
        if self.model.startswith("dall-e"):
            request_kwargs["response_format"] = "b64_json"

        try:
            response = await client.images.edit(**request_kwargs)
        finally:
            await client.close()

        images: list[bytes] = []
        for item in response.data or []:
            b64 = getattr(item, "b64_json", None)
            if b64:
                images.append(base64.b64decode(b64))
                continue
            url = getattr(item, "url", None)
            if url:
                try:
                    images.append(await _download_provider_image(url))
                except Exception:
                    logger.exception(
                        "Failed to download OpenAI image edit URL fallback"
                    )
        return images


class _GeminiImageAdapter(ImageGenerationAdapter):
    def __init__(self, *, model: str, api_key: str) -> None:
        self.provider = ImageGenerationProvider.GEMINI.value
        self.model = model
        self._api_key = api_key

    async def generate(
        self,
        prompt: str,
        *,
        size: str = "1024x1024",
        n: int = 1,
    ) -> list[bytes]:
        from google import genai
        from google.genai import types as genai_types

        client = genai.Client(api_key=self._api_key)

        if self.model.startswith("imagen-"):
            response = await client.aio.models.generate_images(
                model=self.model,
                prompt=prompt,
                config=genai_types.GenerateImagesConfig(
                    number_of_images=n,
                    aspect_ratio=_size_to_aspect_ratio(size),
                ),
            )
            images: list[bytes] = []
            for gi in getattr(response, "generated_images", None) or []:
                img = getattr(gi, "image", None)
                data = getattr(img, "image_bytes", None) if img is not None else None
                if data:
                    images.append(data)
            return images

        # gemini-*-image models: multimodal generate_content with IMAGE modality.
        # The API returns one candidate per call, so we run n requests in
        # parallel for multi-image generation.
        import asyncio

        async def _one_call() -> list[bytes]:
            resp = await client.aio.models.generate_content(
                model=self.model,
                contents=[prompt],
                config=genai_types.GenerateContentConfig(
                    response_modalities=["IMAGE", "TEXT"],
                ),
            )
            out: list[bytes] = []
            for candidate in getattr(resp, "candidates", None) or []:
                content = getattr(candidate, "content", None)
                for part in getattr(content, "parts", None) or []:
                    inline = getattr(part, "inline_data", None)
                    data = getattr(inline, "data", None) if inline is not None else None
                    if data:
                        out.append(data)
            return out

        results = await asyncio.gather(*[_one_call() for _ in range(max(1, n))])
        return [img for batch in results for img in batch]

    async def edit(
        self,
        prompt: str,
        *,
        input_image: bytes,
        size: str = "1024x1024",
        n: int = 1,
    ) -> list[bytes]:
        """Edit ``input_image`` by sending it as multimodal input alongside
        the text prompt. Imagen (``imagen-*``) has no native edit endpoint
        in this client, so editing is only supported on the
        ``gemini-*-image`` multimodal models.
        """
        if self.model.startswith("imagen-"):
            raise NotImplementedError(
                f"Imagen model '{self.model}' does not support image "
                "editing via this adapter; configure a 'gemini-*-image' "
                "model for editing."
            )

        import asyncio

        from google import genai
        from google.genai import types as genai_types

        client = genai.Client(api_key=self._api_key)

        async def _one_call() -> list[bytes]:
            resp = await client.aio.models.generate_content(
                model=self.model,
                contents=[
                    genai_types.Part.from_bytes(
                        data=input_image, mime_type="image/png",
                    ),
                    prompt,
                ],
                config=genai_types.GenerateContentConfig(
                    response_modalities=["IMAGE", "TEXT"],
                ),
            )
            out: list[bytes] = []
            for candidate in getattr(resp, "candidates", None) or []:
                content = getattr(candidate, "content", None)
                for part in getattr(content, "parts", None) or []:
                    inline = getattr(part, "inline_data", None)
                    data = getattr(inline, "data", None) if inline is not None else None
                    if data:
                        out.append(data)
            return out

        results = await asyncio.gather(*[_one_call() for _ in range(max(1, n))])
        return [img for batch in results for img in batch]


# OpenRouter uses POST /images (not /images/generations) and returns
# data[].b64_json. Aspect ratio is specified as "W:H" rather than "WxH".
_OPENROUTER_ASPECT_RATIO_MAP = {
    "1024x1024": "1:1",
    "1024x1792": "9:16",
    "1792x1024": "16:9",
    "1536x1024": "3:2",
    "1024x1536": "2:3",
    "1024x1792": "9:16",
    "1792x1024": "16:9",
}


def _size_to_openrouter_aspect_ratio(size: str) -> str:
    return _OPENROUTER_ASPECT_RATIO_MAP.get(size, "1:1")


class _OpenRouterImageAdapter(ImageGenerationAdapter):
    def __init__(self, *, model: str, api_key: str) -> None:
        self.provider = ImageGenerationProvider.OPENROUTER.value
        self.model = model
        self._api_key = api_key

    async def generate(
        self,
        prompt: str,
        *,
        size: str = "1024x1024",
        n: int = 1,
    ) -> list[bytes]:
        import base64

        body: Dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "n": n,
            "aspect_ratio": _size_to_openrouter_aspect_ratio(size),
        }
        url = f"{OPENROUTER_BASE_URL}/images"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        async with _ai_mode_http_client(self.ai_mode_entry, 120.0) as client:
            response = await client.post(url, headers=headers, json=body)

        if response.status_code >= 400:
            snippet = ""
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    err = payload.get("error")
                    if isinstance(err, dict):
                        snippet = str(err.get("message") or "")
                    else:
                        snippet = str(err or payload.get("message") or "")
            except Exception:
                pass
            logger.error(
                "OpenRouter image generation failed: status=%d body=%r",
                response.status_code,
                response.text[:500],
            )
            raise RuntimeError(
                f"OpenRouter image generation failed (upstream {response.status_code})"
                + (f": {snippet}" if snippet else "")
            )

        try:
            payload = response.json()
        except Exception as exc:
            raise RuntimeError("OpenRouter image generation returned a non-JSON response.") from exc

        images: list[bytes] = []
        for item in (payload.get("data") or []):
            b64 = item.get("b64_json") if isinstance(item, dict) else None
            if b64:
                images.append(base64.b64decode(b64))
        return images


def _build_openai_image(configuration: Dict[str, Any], model_name: str) -> ImageGenerationAdapter:
    return _OpenAIImageAdapter(
        model=model_name,
        api_key=configuration["apiKey"],
        organization=configuration.get("organizationId"),
        base_url=configuration.get("endpoint") or None,
    )


def _build_compatible_image(configuration: Dict[str, Any], model_name: str) -> ImageGenerationAdapter:
    return _OpenAIImageAdapter(
        model=model_name,
        api_key=configuration.get("apiKey") or "not-needed",
        base_url=configuration["endpoint"],
        provider_override=ImageGenerationProvider.OPENAI_COMPATIBLE.value,
    )


_IMAGE_BUILDERS = {
    ImageGenerationProvider.OPENAI.value: _build_openai_image,
    ImageGenerationProvider.OPENAI_COMPATIBLE.value: _build_compatible_image,
    ImageGenerationProvider.GEMINI.value: lambda configuration, model_name: _GeminiImageAdapter(
        model=model_name,
        api_key=configuration["apiKey"],
    ),
    ImageGenerationProvider.OPENROUTER.value: lambda configuration, model_name: _OpenRouterImageAdapter(
        model=model_name,
        api_key=configuration["apiKey"],
    ),
    ImageGenerationProvider.LITELLM_PROXY.value: lambda configuration, model_name: _OpenAIImageAdapter(
        model=model_name,
        api_key=configuration.get("apiKey"),
        base_url=configuration["endpoint"],
        provider_override=ImageGenerationProvider.LITELLM_PROXY.value,
    ),
}


def get_image_generation_model(
    provider: str,
    config: Dict[str, Any],
    model_name: str | None = None,
) -> ImageGenerationAdapter:
    """Return an adapter capable of producing image bytes from a prompt.

    ``config`` follows the same shape used by :func:`get_generator_model` and
    :func:`get_embedding_model`: a dict with a ``configuration`` sub-dict plus
    optional ``isDefault`` flag. The ``configuration.model`` field may carry a
    comma-separated list; we pick the first entry (or validate ``model_name``
    against the list).
    """

    configuration = config["configuration"]
    require_allowed_endpoint(configuration.get("endpoint"))
    is_default = config.get("isDefault")
    model_name = select_model_name(
        configuration,
        model_name,
        is_default=is_default,
        empty_error="No image-generation model configured",
    )

    logger.info(
        f"Getting image generation model: provider={provider}, model_name={model_name}"
    )

    builder = _IMAGE_BUILDERS.get(provider)
    if builder is None:
        raise ValueError(f"Unsupported image generation provider: {provider}")
    configuration = vetted_model_configuration(provider, configuration, config)
    adapter = builder(configuration, model_name)
    adapter.identity_forwarding = _forwarding_configuration(configuration)
    adapter.ai_mode_entry = ("imageGeneration", provider, config)
    return adapter


# ---------------------------------------------------------------------------
# Text-to-Speech (TTS)
# ---------------------------------------------------------------------------


_OPENAI_TTS_DEFAULT_VOICE = "alloy"
_OPENAI_TTS_VALID_FORMATS = {"mp3", "opus", "aac", "flac", "wav", "pcm"}
_TTS_FORMAT_TO_MIME = {
    "mp3": "audio/mpeg",
    "opus": "audio/ogg",
    "aac": "audio/aac",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "pcm": "audio/pcm",
}


def tts_format_mime(response_format: str) -> str:
    """Return an HTTP ``Content-Type`` string for a given TTS format."""
    return _TTS_FORMAT_TO_MIME.get(response_format, "application/octet-stream")


class TTSAdapter:
    """Thin wrapper around a TTS provider SDK that returns raw audio bytes."""

    identity_forwarding: Mapping[str, Any] | None = None
    # (model type, provider, model entry), set by the factory: the AI mode's guards for its clients.
    ai_mode_entry: tuple[str, str, Mapping[str, Any]] | None = None
    provider: str
    model: str
    default_voice: str = _OPENAI_TTS_DEFAULT_VOICE
    default_format: str = "mp3"

    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        response_format: str | None = None,
        speed: float = 1.0,
    ) -> bytes:
        raise NotImplementedError


class _OpenAITTSAdapter(TTSAdapter):
    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        organization: str | None = None,
        default_voice: str | None = None,
        default_format: str | None = None,
        base_url: str | None = None,
        provider_override: str | None = None,
    ) -> None:
        self.provider = provider_override or TTSProvider.OPENAI.value
        self.model = model
        self._api_key = api_key
        self._organization = organization
        self.default_voice = default_voice or _OPENAI_TTS_DEFAULT_VOICE
        self.default_format = default_format or "mp3"
        self._base_url = base_url or None

    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        response_format: str | None = None,
        speed: float = 1.0,
    ) -> bytes:
        from openai import AsyncOpenAI

        fmt = (response_format or self.default_format or "mp3").lower()
        if fmt not in _OPENAI_TTS_VALID_FORMATS:
            fmt = "mp3"

        client_kwargs: Dict[str, Any] = {
            "api_key": self._api_key,
            "organization": self._organization,
        }
        client_kwargs.update(_media_client_kwargs(self._base_url, self.identity_forwarding, self.ai_mode_entry))

        client = AsyncOpenAI(**client_kwargs)
        try:
            response = await client.audio.speech.create(
                model=self.model,
                voice=voice or self.default_voice,
                input=text,
                response_format=fmt,
                speed=speed,
            )
            return await response.aread()
        finally:
            await client.close()


# Gemini's generateContent TTS endpoint returns raw PCM: signed 16-bit, mono,
# 24 kHz. We always receive those bytes and then (a) wrap in a WAV container
# for the "wav" format, (b) return them untouched for "pcm", or (c) shell out
# to ffmpeg for the other compressed formats.
_GEMINI_TTS_DEFAULT_VOICE = "Kore"
_GEMINI_TTS_VALID_FORMATS = {"wav", "pcm", "mp3", "opus", "aac", "flac"}
_GEMINI_TTS_PCM_SAMPLE_RATE = 24000
_GEMINI_TTS_PCM_SAMPLE_WIDTH = 2  # 16-bit
_GEMINI_TTS_PCM_CHANNELS = 1


def _wrap_pcm_as_wav(
    pcm: bytes,
    *,
    sample_rate: int = _GEMINI_TTS_PCM_SAMPLE_RATE,
    sample_width: int = _GEMINI_TTS_PCM_SAMPLE_WIDTH,
    channels: int = _GEMINI_TTS_PCM_CHANNELS,
) -> bytes:
    """Wrap raw signed 16-bit mono PCM in a minimal WAV container."""
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(sample_width)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buf.getvalue()


async def _reencode_pcm_via_ffmpeg(
    pcm: bytes,
    *,
    target_format: str,
    sample_rate: int = _GEMINI_TTS_PCM_SAMPLE_RATE,
    channels: int = _GEMINI_TTS_PCM_CHANNELS,
) -> bytes:
    """Use ffmpeg to transcode raw 16-bit PCM to mp3/opus/aac/flac/etc."""
    import asyncio

    # Map our public format name to the ffmpeg output muxer. Opus is wrapped
    # in ogg so browsers / <audio> elements can play it back.
    muxer = {
        "mp3": "mp3",
        "opus": "ogg",
        "aac": "adts",
        "flac": "flac",
        "wav": "wav",
    }.get(target_format, target_format)

    try:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(sample_rate),
            "-ac",
            str(channels),
            "-i",
            "pipe:0",
            "-f",
            muxer,
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Encoding Gemini TTS audio to "
            f"{target_format!r} requires ffmpeg on the backend host. Install "
            "ffmpeg or pick the 'wav' / 'pcm' output format instead."
        ) from exc

    stdout, stderr = await process.communicate(input=pcm)
    if process.returncode != 0:
        err_msg = (stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"ffmpeg failed to encode Gemini TTS output as {target_format} "
            f"(exit {process.returncode}): {err_msg or 'no stderr output'}"
        )
    if not stdout:
        raise RuntimeError(
            f"ffmpeg produced no output while encoding Gemini TTS audio as {target_format}."
        )
    return stdout


class _GeminiTTSAdapter(TTSAdapter):
    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        default_voice: str | None = None,
        default_format: str | None = None,
        endpoint: str | None = None,
    ) -> None:
        self.provider = TTSProvider.GEMINI.value
        self.model = model
        self._api_key = api_key
        self.default_voice = default_voice or _GEMINI_TTS_DEFAULT_VOICE
        self.default_format = (default_format or "wav").lower()
        self._endpoint = (
            endpoint or "https://generativelanguage.googleapis.com"
        ).rstrip("/")

    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        response_format: str | None = None,
        speed: float = 1.0,
    ) -> bytes:
        import base64

        fmt = (response_format or self.default_format or "wav").lower()
        if fmt not in _GEMINI_TTS_VALID_FORMATS:
            fmt = "wav"

        chosen_voice = voice or self.default_voice or _GEMINI_TTS_DEFAULT_VOICE
        url = f"{self._endpoint}/v1beta/models/{self.model}:generateContent"
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        body: Dict[str, Any] = {
            "contents": [{"parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": chosen_voice},
                    }
                },
            },
        }
        # Gemini TTS ignores `speed` today; we accept it for parity with the
        # OpenAI adapter but don't forward it.
        _ = speed

        async with _ai_mode_http_client(self.ai_mode_entry, 120.0) as client:
            response = await client.post(url, headers=headers, json=body)

        if response.status_code >= 400:
            snippet = ""
            try:
                data = response.json()
                if isinstance(data, dict):
                    err = data.get("error")
                    if isinstance(err, dict):
                        snippet = str(err.get("message") or "")
            except Exception:
                pass
            logger.error(
                "Gemini TTS synthesis failed: status=%d body=%r",
                response.status_code,
                response.text[:500],
            )
            raise RuntimeError(
                f"Gemini TTS synthesis failed (upstream {response.status_code})"
                + (f": {snippet}" if snippet else "")
            )

        try:
            payload = response.json()
        except Exception as exc:
            raise RuntimeError(
                "Gemini TTS returned a non-JSON response."
            ) from exc

        candidates = payload.get("candidates") if isinstance(payload, dict) else None
        inline_b64: str | None = None
        if isinstance(candidates, list) and candidates:
            parts = (
                candidates[0].get("content", {}).get("parts", [])
                if isinstance(candidates[0], dict)
                else []
            )
            for part in parts:
                if not isinstance(part, dict):
                    continue
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict) and inline.get("data"):
                    inline_b64 = str(inline["data"])
                    break

        if not inline_b64:
            raise RuntimeError(
                "Gemini TTS response did not contain inline audio data."
            )

        pcm = base64.b64decode(inline_b64)
        if fmt == "pcm":
            return pcm
        if fmt == "wav":
            return _wrap_pcm_as_wav(pcm)
        return await _reencode_pcm_via_ffmpeg(pcm, target_format=fmt)


def _build_openai_tts(configuration: Dict[str, Any], model_name: str) -> TTSAdapter:
    return _OpenAITTSAdapter(
        model=model_name,
        api_key=configuration["apiKey"],
        organization=configuration.get("organizationId"),
        default_voice=configuration.get("voice"),
        default_format=configuration.get("responseFormat"),
        base_url=configuration.get("endpoint") or None,
    )


def _build_compatible_tts(configuration: Dict[str, Any], model_name: str) -> TTSAdapter:
    return _OpenAITTSAdapter(
        model=model_name,
        api_key=configuration.get("apiKey") or "not-needed",
        default_voice=configuration.get("voice"),
        default_format=configuration.get("responseFormat"),
        base_url=configuration["endpoint"],
        provider_override=TTSProvider.OPENAI_COMPATIBLE.value,
    )


_TTS_BUILDERS = {
    TTSProvider.OPENAI.value: _build_openai_tts,
    TTSProvider.OPENAI_COMPATIBLE.value: _build_compatible_tts,
    TTSProvider.GEMINI.value: lambda configuration, model_name: _GeminiTTSAdapter(
        model=model_name,
        api_key=configuration["apiKey"],
        default_voice=configuration.get("voice"),
        default_format=configuration.get("responseFormat"),
        endpoint=configuration.get("endpoint") or None,
    ),
    TTSProvider.OPENROUTER.value: lambda configuration, model_name: _OpenAITTSAdapter(
        model=model_name,
        api_key=configuration["apiKey"],
        default_voice=configuration.get("voice"),
        default_format=configuration.get("responseFormat"),
        base_url=OPENROUTER_BASE_URL,
        provider_override=TTSProvider.OPENROUTER.value,
    ),
    TTSProvider.LITELLM_PROXY.value: lambda configuration, model_name: _OpenAITTSAdapter(
        model=model_name,
        api_key=configuration.get("apiKey"),
        default_voice=configuration.get("voice"),
        default_format=configuration.get("responseFormat"),
        base_url=configuration["endpoint"],
        provider_override=TTSProvider.LITELLM_PROXY.value,
    ),
}


def get_tts_model(
    provider: str,
    config: Dict[str, Any],
    model_name: str | None = None,
) -> TTSAdapter:
    """Return a TTS adapter for the given provider/config.

    Mirrors the ``get_image_generation_model`` signature.
    """
    configuration = config["configuration"]
    require_allowed_endpoint(configuration.get("endpoint"))
    is_default = config.get("isDefault")
    model_name = select_model_name(
        configuration,
        model_name,
        is_default=is_default,
        empty_error="No TTS model configured",
    )

    logger.info(f"Getting TTS model: provider={provider}, model_name={model_name}")

    builder = _TTS_BUILDERS.get(provider)
    if builder is None:
        raise ValueError(f"Unsupported TTS provider: {provider}")
    configuration = vetted_model_configuration(provider, configuration, config)
    adapter = builder(configuration, model_name)
    adapter.identity_forwarding = _forwarding_configuration(configuration)
    adapter.ai_mode_entry = ("tts", provider, config)
    return adapter


# ---------------------------------------------------------------------------
# Speech-to-Text (STT)
# ---------------------------------------------------------------------------


# What a speech-to-text provider's 4xx means for the person who recorded: a key it rejected is the admin's to fix,
# a request it could not read is the recording's fault.
_STT_KEY_REJECTED_STATUSES = frozenset({401, 403})
_STT_AUDIO_UNREADABLE_STATUSES = frozenset({400, 413, 415, 422})


def stt_refusal_reason(status: int | None) -> str | None:
    """``"key_rejected"`` or ``"audio_unreadable"`` for a speech-to-text provider's HTTP status, else ``None``."""
    if status in _STT_KEY_REJECTED_STATUSES:
        return "key_rejected"
    if status in _STT_AUDIO_UNREADABLE_STATUSES:
        return "audio_unreadable"
    return None


class SpeechToTextError(RuntimeError):
    """A transcription the provider answered with an HTTP error, or audio that could not be decoded.

    ``status_code`` is the provider's status when it answered. ``reason`` is ``"key_rejected"``,
    ``"audio_unreadable"`` or ``None`` (any other failure). The message is for the log only: it may
    quote the provider.
    """

    def __init__(self, message: str, *, status_code: int | None = None, reason: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason if reason is not None else stt_refusal_reason(status_code)


class STTAdapter:
    """Thin wrapper around an STT provider SDK that returns a transcript."""

    identity_forwarding: Mapping[str, Any] | None = None
    # (model type, provider, model entry), set by the factory: the AI mode's guards for its clients.
    ai_mode_entry: tuple[str, str, Mapping[str, Any]] | None = None
    provider: str
    model: str

    async def transcribe(
        self,
        audio: bytes,
        *,
        mime: str = "audio/webm",
        filename: str | None = None,
        language: str | None = None,
    ) -> str:
        raise NotImplementedError


def _stt_filename_for_mime(mime: str, fallback: str | None = None) -> str:
    if fallback:
        return fallback
    ext_map = {
        "audio/webm": "audio.webm",
        "audio/ogg": "audio.ogg",
        "audio/mp4": "audio.mp4",
        "audio/m4a": "audio.m4a",
        "audio/mpeg": "audio.mp3",
        "audio/wav": "audio.wav",
        "audio/x-wav": "audio.wav",
        "audio/flac": "audio.flac",
    }
    return ext_map.get(mime.lower(), "audio.webm")


class _OpenAISTTAdapter(STTAdapter):
    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        organization: str | None = None,
        base_url: str | None = None,
        provider_override: str | None = None,
    ) -> None:
        self.provider = provider_override or STTProvider.OPENAI.value
        self.model = model
        self._api_key = api_key
        self._organization = organization
        self._base_url = base_url or None

    async def transcribe(
        self,
        audio: bytes,
        *,
        mime: str = "audio/webm",
        filename: str | None = None,
        language: str | None = None,
    ) -> str:
        from openai import AsyncOpenAI

        client_kwargs: Dict[str, Any] = {
            "api_key": self._api_key,
            "organization": self._organization,
        }
        client_kwargs.update(_media_client_kwargs(self._base_url, self.identity_forwarding, self.ai_mode_entry))
        client = AsyncOpenAI(**client_kwargs)
        file_tuple = (
            _stt_filename_for_mime(mime, filename),
            audio,
            mime or "application/octet-stream",
        )
        try:
            kwargs: Dict[str, Any] = {
                "model": self.model,
                "file": file_tuple,
            }
            if language:
                kwargs["language"] = language
            response = await client.audio.transcriptions.create(**kwargs)
        finally:
            await client.close()

        text = getattr(response, "text", None)
        if text is None and isinstance(response, dict):
            text = response.get("text")
        return text or ""


# Process-level cache so we don't reload the Whisper weights on every request.
# Keyed by (model_name, device, compute_type, download_root).
_WHISPER_MODEL_CACHE: Dict[tuple, Any] = {}


class _WhisperLocalSTTAdapter(STTAdapter):
    def __init__(
        self,
        *,
        model: str,
        device: str = "auto",
        compute_type: str = "int8",
        download_root: str | None = None,
    ) -> None:
        self.provider = STTProvider.WHISPER.value
        self.model = model
        self._device = device or "auto"
        self._compute_type = compute_type or "int8"
        self._download_root = download_root or None

    def _get_whisper_model(self) -> Any:
        key = (
            self.model,
            self._device,
            self._compute_type,
            self._download_root,
        )
        cached = _WHISPER_MODEL_CACHE.get(key)
        if cached is not None:
            return cached

        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise RuntimeError(
                "The 'whisper' STT provider requires the 'faster-whisper' "
                "package. Install dependencies (e.g. pip install faster-whisper) "
                "or reinstall this service."
            ) from exc

        logger.info(
            f"Loading faster-whisper model='{self.model}' device='{self._device}' "
            f"compute_type='{self._compute_type}'"
        )
        whisper_kwargs: Dict[str, Any] = {
            "device": self._device,
            "compute_type": self._compute_type,
        }
        if self._download_root:
            whisper_kwargs["download_root"] = self._download_root

        model_instance = WhisperModel(self.model, **whisper_kwargs)
        _WHISPER_MODEL_CACHE[key] = model_instance
        return model_instance

    async def transcribe(
        self,
        audio: bytes,
        *,
        mime: str = "audio/webm",
        filename: str | None = None,
        language: str | None = None,
    ) -> str:
        import asyncio
        import io

        def _run() -> str:
            whisper_model = self._get_whisper_model()
            segments, _info = whisper_model.transcribe(
                io.BytesIO(audio),
                language=language,
            )
            parts: list[str] = []
            for seg in segments:
                text = getattr(seg, "text", "") or ""
                if text:
                    parts.append(text)
            return "".join(parts).strip()

        return await asyncio.to_thread(_run)


# Wispr Flow expects 16 kHz mono WAV, base64-encoded, <= 25 MB / 6 min.
# We transcode server-side using ffmpeg so any format the browser produces
# (webm/opus, mp4/aac, wav, mp3, etc.) is accepted.
_WISPR_DEFAULT_ENDPOINT = "https://platform-api.wisprflow.ai"
_WISPR_MAX_WAV_BYTES = 25 * 1024 * 1024


async def _transcode_to_wispr_wav(audio: bytes) -> bytes:
    """Run ffmpeg to convert arbitrary input audio to 16 kHz mono WAV.

    Raises ``RuntimeError`` with an operator-friendly message if ffmpeg
    isn't installed on PATH or the transcode fails.
    """
    import asyncio

    try:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "wav",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "The 'wispr' STT provider requires ffmpeg to transcode audio to "
            "16 kHz WAV. Install ffmpeg on the backend host (e.g. "
            "'apt-get install ffmpeg' or 'brew install ffmpeg') and retry."
        ) from exc

    stdout, stderr = await process.communicate(input=audio)
    if process.returncode != 0:
        err_msg = (stderr or b"").decode("utf-8", errors="replace").strip()
        raise SpeechToTextError(
            f"ffmpeg failed to transcode audio for Wispr Flow (exit {process.returncode}): "
            f"{err_msg or 'no stderr output'}",
            reason="audio_unreadable",
        )
    if not stdout:
        raise RuntimeError(
            "ffmpeg produced no output while transcoding audio for Wispr Flow."
        )
    return stdout


class _WisprFlowSTTAdapter(STTAdapter):
    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        endpoint: str | None = None,
        default_language: str | None = None,
        default_app_type: str | None = None,
    ) -> None:
        self.provider = STTProvider.WISPR.value
        self.model = model
        self._api_key = api_key
        self._endpoint = (endpoint or _WISPR_DEFAULT_ENDPOINT).rstrip("/")
        self._default_language = (default_language or "").strip() or None
        self._default_app_type = (default_app_type or "ai").strip() or "ai"

    async def transcribe(
        self,
        audio: bytes,
        *,
        mime: str = "audio/webm",
        filename: str | None = None,
        language: str | None = None,
    ) -> str:
        import base64

        wav_bytes = await _transcode_to_wispr_wav(audio)
        if len(wav_bytes) > _WISPR_MAX_WAV_BYTES:
            raise RuntimeError(
                f"Transcoded audio is {len(wav_bytes)} bytes which exceeds "
                f"Wispr Flow's 25 MB ceiling. Shorten the recording."
            )

        payload_audio = base64.b64encode(wav_bytes).decode("ascii")
        properties: Dict[str, Any] = {
            "app_type": self._default_app_type,
        }
        lang = (language or self._default_language or "").strip()
        if lang:
            properties["language"] = lang

        url = f"{self._endpoint}/api/v1/dash/api"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        body: Dict[str, Any] = {
            "audio": payload_audio,
            "properties": properties,
        }

        async with _ai_mode_http_client(self.ai_mode_entry, 60.0) as client:
            response = await client.post(url, headers=headers, json=body)

        if response.status_code >= 400:
            # Avoid leaking the raw upstream body (may include request ids).
            # Log details server-side via the module logger and surface a
            # compact error to the caller.
            snippet = ""
            try:
                data = response.json()
                if isinstance(data, dict):
                    snippet = str(data.get("detail") or data.get("message") or "")
            except Exception:
                pass
            logger.error(
                "Wispr Flow transcription failed: status=%d body=%r",
                response.status_code,
                response.text[:500],
            )
            raise SpeechToTextError(
                f"Wispr Flow transcription failed (upstream {response.status_code})"
                + (f": {snippet}" if snippet else ""),
                status_code=response.status_code,
            )

        try:
            data = response.json()
        except Exception as exc:
            raise RuntimeError(
                "Wispr Flow returned a non-JSON response."
            ) from exc

        if not isinstance(data, dict):
            return ""
        text = data.get("text")
        return text if isinstance(text, str) else ""


# Gemini STT piggybacks on the generic multimodal generateContent endpoint:
# we pass inline audio bytes plus a short prompt asking for a verbatim
# transcript. Request size (incl. audio) must stay under 20 MB.
_GEMINI_STT_TRANSCRIBE_PROMPT = (
    "Transcribe the following audio verbatim. Return only the raw transcript "
    "text with no additional commentary, formatting, or quotation marks."
)
_GEMINI_STT_MIME_MAP = {
    "audio/webm": "audio/webm",
    "audio/ogg": "audio/ogg",
    "audio/mp4": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "audio/mpeg": "audio/mp3",
    "audio/mp3": "audio/mp3",
    "audio/wav": "audio/wav",
    "audio/x-wav": "audio/wav",
    "audio/flac": "audio/flac",
    "audio/aac": "audio/aac",
}

# When the browser sends ``application/octet-stream`` (no real audio/* type),
# infer from the upload filename so Gemini receives a supported audio MIME.
_GEMINI_STT_OCTET_EXT_MAP = {
    "webm": "audio/webm",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "mp4": "audio/mp4",
    "m4a": "audio/mp4",
    "mp3": "audio/mp3",
    "wav": "audio/wav",
    "flac": "audio/flac",
    "aac": "audio/aac",
}


def _gemini_stt_mime(mime: str, filename: str | None = None) -> str:
    """Normalize a browser-supplied mime to a Gemini-accepted value."""
    if not mime:
        return "audio/mp3"
    normalized = mime.split(";")[0].strip().lower()
    if normalized in ("application/octet-stream", "binary/octet-stream"):
        if filename and "." in filename:
            ext = filename.rsplit(".", 1)[-1].strip().lower()
            mapped = _GEMINI_STT_OCTET_EXT_MAP.get(ext)
            if mapped:
                return mapped
        # Typical MediaRecorder default when the pipeline drops audio/*
        return "audio/webm"
    return _GEMINI_STT_MIME_MAP.get(normalized, normalized or "audio/mp3")


def _gemini_key_invalid(status: int, message: str) -> bool:
    """Gemini answers a wrong API key with 400 INVALID_ARGUMENT, which would otherwise read as unreadable audio."""
    return status == 400 and "api key not valid" in message.lower()


class _GeminiSTTAdapter(STTAdapter):
    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        endpoint: str | None = None,
    ) -> None:
        self.provider = STTProvider.GEMINI.value
        self.model = model
        self._api_key = api_key
        self._endpoint = (
            endpoint or "https://generativelanguage.googleapis.com"
        ).rstrip("/")

    async def transcribe(
        self,
        audio: bytes,
        *,
        mime: str = "audio/webm",
        filename: str | None = None,
        language: str | None = None,
    ) -> str:
        import base64

        effective_mime = _gemini_stt_mime(mime, filename)
        prompt = _GEMINI_STT_TRANSCRIBE_PROMPT
        if language:
            prompt = f"{prompt} The speaker is using language code '{language}'."

        url = f"{self._endpoint}/v1beta/models/{self.model}:generateContent"
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        body: Dict[str, Any] = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {
                            "inlineData": {
                                "mimeType": effective_mime,
                                "data": base64.b64encode(audio).decode("ascii"),
                            }
                        },
                    ]
                }
            ],
            "generationConfig": {"responseModalities": ["TEXT"]},
        }

        async with _ai_mode_http_client(self.ai_mode_entry, 120.0) as client:
            response = await client.post(url, headers=headers, json=body)

        if response.status_code >= 400:
            snippet = ""
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    err = payload.get("error")
                    if isinstance(err, dict):
                        snippet = str(err.get("message") or "")
            except Exception:
                pass
            logger.error(
                "Gemini STT transcription failed: status=%d body=%r",
                response.status_code,
                response.text[:500],
            )
            raise SpeechToTextError(
                f"Gemini STT transcription failed (upstream {response.status_code})"
                + (f": {snippet}" if snippet else ""),
                status_code=response.status_code,
                reason="key_rejected" if _gemini_key_invalid(response.status_code, snippet) else None,
            )

        try:
            payload = response.json()
        except Exception as exc:
            raise RuntimeError(
                "Gemini STT returned a non-JSON response."
            ) from exc

        if not isinstance(payload, dict):
            return ""

        candidates = payload.get("candidates") or []
        if not isinstance(candidates, list) or not candidates:
            return ""

        parts = (
            candidates[0].get("content", {}).get("parts", [])
            if isinstance(candidates[0], dict)
            else []
        )
        pieces: list[str] = []
        for part in parts:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str) and text:
                    pieces.append(text)
        return "".join(pieces).strip()


# ---------------------------------------------------------------------------
# OpenRouter STT — JSON body with base64 audio (not multipart upload)
# ---------------------------------------------------------------------------

_OPENROUTER_STT_FORMAT_MAP = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "mp4",
    "audio/m4a": "m4a",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/flac": "flac",
    "audio/aac": "aac",
}

_OPENROUTER_STT_EXT_MAP = {
    "webm": "webm",
    "ogg": "ogg",
    "opus": "ogg",
    "mp4": "mp4",
    "m4a": "m4a",
    "mp3": "mp3",
    "wav": "wav",
    "flac": "flac",
    "aac": "aac",
}


def _openrouter_stt_format(mime: str, filename: str | None = None) -> str:
    """Map a browser-supplied MIME type to an OpenRouter audio format string."""
    if not mime:
        return "webm"
    normalized = mime.split(";")[0].strip().lower()
    if normalized in ("application/octet-stream", "binary/octet-stream"):
        if filename and "." in filename:
            ext = filename.rsplit(".", 1)[-1].strip().lower()
            mapped = _OPENROUTER_STT_EXT_MAP.get(ext)
            if mapped:
                return mapped
        return "webm"
    return _OPENROUTER_STT_FORMAT_MAP.get(normalized, "webm")


class _OpenRouterSTTAdapter(STTAdapter):
    def __init__(self, *, model: str, api_key: str) -> None:
        self.provider = STTProvider.OPENROUTER.value
        self.model = model
        self._api_key = api_key

    async def transcribe(
        self,
        audio: bytes,
        *,
        mime: str = "audio/webm",
        filename: str | None = None,
        language: str | None = None,
    ) -> str:
        import base64

        fmt = _openrouter_stt_format(mime, filename)
        body: Dict[str, Any] = {
            "model": self.model,
            "input_audio": {
                "data": base64.b64encode(audio).decode("ascii"),
                "format": fmt,
            },
        }
        if language:
            body["language"] = language

        url = f"{OPENROUTER_BASE_URL}/audio/transcriptions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        async with _ai_mode_http_client(self.ai_mode_entry, 120.0) as client:
            response = await client.post(url, headers=headers, json=body)

        if response.status_code >= 400:
            snippet = ""
            try:
                data = response.json()
                if isinstance(data, dict):
                    err = data.get("error")
                    if isinstance(err, dict):
                        snippet = str(err.get("message") or "")
                    else:
                        snippet = str(err or data.get("message") or "")
            except Exception:
                pass
            logger.error(
                "OpenRouter STT transcription failed: status=%d body=%r",
                response.status_code,
                response.text[:500],
            )
            raise SpeechToTextError(
                f"OpenRouter STT transcription failed (upstream {response.status_code})"
                + (f": {snippet}" if snippet else ""),
                status_code=response.status_code,
            )

        try:
            data = response.json()
        except Exception as exc:
            raise RuntimeError("OpenRouter STT returned a non-JSON response.") from exc

        if not isinstance(data, dict):
            return ""
        text = data.get("text")
        return text if isinstance(text, str) else ""


def _build_openai_stt(configuration: Dict[str, Any], model_name: str) -> STTAdapter:
    return _OpenAISTTAdapter(
        model=model_name,
        api_key=configuration["apiKey"],
        organization=configuration.get("organizationId"),
        base_url=configuration.get("endpoint") or None,
    )


def _build_compatible_stt(configuration: Dict[str, Any], model_name: str) -> STTAdapter:
    return _OpenAISTTAdapter(
        model=model_name,
        api_key=configuration.get("apiKey") or "not-needed",
        base_url=configuration["endpoint"],
        provider_override=STTProvider.OPENAI_COMPATIBLE.value,
    )


_STT_BUILDERS = {
    STTProvider.OPENAI.value: _build_openai_stt,
    STTProvider.OPENAI_COMPATIBLE.value: _build_compatible_stt,
    STTProvider.WHISPER.value: lambda configuration, model_name: _WhisperLocalSTTAdapter(
        model=model_name,
        device=configuration.get("device", "auto"),
        compute_type=configuration.get("computeType", "int8"),
        download_root=configuration.get("modelDir") or None,
    ),
    STTProvider.WISPR.value: lambda configuration, model_name: _WisprFlowSTTAdapter(
        model=model_name,
        api_key=configuration["apiKey"],
        endpoint=configuration.get("endpoint") or None,
        default_language=configuration.get("language") or None,
        default_app_type=configuration.get("appType") or "ai",
    ),
    STTProvider.GEMINI.value: lambda configuration, model_name: _GeminiSTTAdapter(
        model=model_name,
        api_key=configuration["apiKey"],
        endpoint=configuration.get("endpoint") or None,
    ),
    STTProvider.OPENROUTER.value: lambda configuration, model_name: _OpenRouterSTTAdapter(
        model=model_name,
        api_key=configuration["apiKey"],
    ),
    STTProvider.LITELLM_PROXY.value: lambda configuration, model_name: _OpenAISTTAdapter(
        model=model_name,
        api_key=configuration.get("apiKey"),
        base_url=configuration["endpoint"],
        provider_override=STTProvider.LITELLM_PROXY.value,
    ),
}


def get_stt_model(
    provider: str,
    config: Dict[str, Any],
    model_name: str | None = None,
) -> STTAdapter:
    """Return an STT adapter for the given provider/config."""
    configuration = config["configuration"]
    require_allowed_endpoint(configuration.get("endpoint"))
    is_default = config.get("isDefault")
    model_name = select_model_name(
        configuration,
        model_name,
        is_default=is_default,
        empty_error="No STT model configured",
    )

    logger.info(f"Getting STT model: provider={provider}, model_name={model_name}")

    builder = _STT_BUILDERS.get(provider)
    if builder is None:
        raise ValueError(f"Unsupported STT provider: {provider}")
    configuration = vetted_model_configuration(provider, configuration, config)
    adapter = builder(configuration, model_name)
    adapter.identity_forwarding = _forwarding_configuration(configuration)
    adapter.ai_mode_entry = ("stt", provider, config)
    return adapter
