from collections.abc import Mapping
from enum import Enum
from typing import Any

from app.ai_mode.contract import env_deployment_floor

AZURE_EMBEDDING_API_VERSION = "2024-02-01"
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-large-en-v1.5"
# What the built-in embedding service offers a new install set up in a Private mode (PIPESHUB_AI_MODE): multilingual,
# and int8 on a CPU within cosine 0.99 of its float vectors. Installs keep the model they were set up with.
PRIVATE_MODE_EMBEDDING_MODEL = "BAAI/bge-m3"
# Pinned in Private modes (app/ai_mode/prefetch.py): the revision the int8 parity gate was measured on.
PRIVATE_MODE_EMBEDDING_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"

# Embedding providers whose model the bundled embedding server runs; every other one is a hosted API.
LOCAL_EMBEDDING_PROVIDERS = frozenset({"default", "huggingFace", "sentenceTransformers"})


def iter_model_names(configuration: Mapping[str, Any] | None) -> list[str]:
    """Split a stored ``configuration.model`` into individual names.

    Older entries kept several models in one comma-separated string. New
    entries store one name. Both shapes go through this helper.
    """
    if not isinstance(configuration, Mapping):
        return []
    raw = configuration.get("model")
    if raw is None:
        return []
    return [name.strip() for name in str(raw).split(",") if name.strip()]


def fallback_embedding_model() -> str:
    """The model the built-in provider embeds with when no saved entry names one: ``PRIVATE_MODE_EMBEDDING_MODEL`` on
    an install held to a Private mode (``PIPESHUB_AI_MODE``), else ``DEFAULT_EMBEDDING_MODEL``, which existing indexes
    were built with. The deployment's floor, not the mode an admin picks, so switching the mode never changes the model
    an index was built with. A floor that names no mode raises ``InvalidAiModeEnv``: never read as cloud."""
    return PRIVATE_MODE_EMBEDDING_MODEL if env_deployment_floor() else DEFAULT_EMBEDDING_MODEL


def embedder_in_use(ai_models: object) -> tuple[str, str]:
    """``(provider, model)`` the app embeds with, given the saved AI model settings: the default embedding entry, else
    the first. An entry that names no model, or no saved entry at all, embeds with ``fallback_embedding_model()``; with
    no entry that is the built-in ("default") provider. Search, the embedding server's warm-up and the Private-mode
    model prefetch all resolve it here."""
    configs = ai_models.get("embedding") if isinstance(ai_models, dict) else None
    entries = [c for c in configs if isinstance(c, dict)] if isinstance(configs, list) else []
    if not entries:
        return "default", fallback_embedding_model()
    chosen = next((c for c in entries if c.get("isDefault")), entries[0])
    # The first name, stripped, as the app picks it (``select_model_name``).
    names = iter_model_names(chosen.get("configuration"))
    return str(chosen.get("provider") or ""), names[0] if names else fallback_embedding_model()


EMBEDDING_SERVER_PORT = 8002
DEFAULT_EMBEDDING_SERVER_URL = f"http://localhost:{EMBEDDING_SERVER_PORT}"
EMBEDDING_SERVER_MAX_RETRIES = 5
EMBEDDING_SERVER_REQUEST_TIMEOUT_SECONDS = 600.0
# Request header that marks an embedding request to the bundled server as a
# search query. The server encodes queries ahead of bulk indexing batches
# (embedding_main.EncodeGate); any other value, or none, is bulk.
EMBEDDING_PRIORITY_HEADER = "X-Embedding-Priority"
EMBEDDING_PRIORITY_QUERY = "query"
# Request header that carries the cost class of the record an indexing batch belongs to (small, large, huge)
# under PARSE_ADMISSION=classes. The server's encode gate serves small ahead of large and huge.
PARSE_CLASS_HEADER = "X-Parse-Class"
# One /v1/tokenize request: the server rejects more (413), the indexing client splits to fit.
TOKENIZE_MAX_ITEMS = 2048
TOKENIZE_MAX_CHARS = 2_000_000

# Bound on one HTTP attempt to a hosted embedding API. The provider SDKs
# default to 600s and retry twice on top, so without this a single stalled
# request consumes the caller's whole per-batch budget and reports as a
# timeout with nothing to distinguish it from a slow model.
REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS = 60.0

# Bound on one attempt to embed a search query with a hosted API. A query is one
# short string that comes back in well under a second; the 60s above is sized for
# indexing batches, and a search that waits it out on one stalled request answers
# after its caller has given up, while a fresh attempt answers at once.
QUERY_EMBEDDING_ATTEMPT_TIMEOUT_SECONDS = 15.0

# How long a search query's embedding keeps retrying a provider 429 (time slept, bounded by the request's deadline).
# An indexing run can hold the same provider key at its quota; its pace yields to the query's 429 (see
# query_embed_rate), and a few seconds of backoff was not enough to see the window reopen.
QUERY_EMBEDDING_THROTTLE_WINDOW_SECONDS = 20.0

# For a local model (the embedding server, or a provider on an internal address), one deadline over all
# attempts to embed a search query. It may be loading on first use or after an idle unload, so no single
# attempt is cut short; but without a deadline a server that accepts the connection and never answers
# holds the search for the client's own timeout (600s per attempt, retried).
LOCAL_QUERY_EMBEDDING_DEADLINE_SECONDS = 60.0

class OCRProvider(Enum):
    AZURE_DI = "azureDI"
    VLM_OCR = "vlmOCR"

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
ATLASCLOUD_BASE_URL = "https://api.atlascloud.ai/v1"

class AzureOpenAILLM(Enum):
    AZURE_OPENAI_VERSION = "2025-04-01-preview"

class AzureDocIntelligenceModel(Enum):
    PREBUILT_DOCUMENT = "prebuilt-document"


class ReasoningEffort(str, Enum):
    """Platform-normalized reasoning effort levels, forwarded to LangChain's
    standard ``reasoning_effort`` constructor parameter (langchain-core>=1.5.2)
    for reasoning-capable models. Absence of this field (``None``) means "no
    explicit choice" — the LLM factory applies ``DEFAULT_REASONING_EFFORT``
    for reasoning-capable models — and must NOT be translated into the string
    ``"none"``.

    ``NONE`` is kept as a valid enum value for backward compatibility with
    already-persisted conversations/agents and is still accepted on the wire,
    but no longer actually disables reasoning: the LLM factory
    (``app/utils/aimodels.py::_reasoning_effort_kwargs``) silently floors it
    to ``LOW`` instead, since fully disabling reasoning made some models
    prone to hallucinating malformed tool-call names. It is not offered as a
    choice in either UI selector (chat's ``model-selector-panel.tsx`` or the
    agent builder's ``agent-core-node.tsx``).
    """

    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    MAX = "max"


REASONING_EFFORT_VALUES = frozenset(item.value for item in ReasoningEffort)

# Applied by the LLM factory (`_reasoning_effort_kwargs`) whenever a
# reasoning-capable model has no explicit effort — from the user's selection,
# an agent's `defaultReasoningEffort`, the model's own `defaultReasoningEffort`,
# or any other caller. Reasoning-capable models should reason thoroughly by
# default rather than falling back to whatever a given provider's own default
# happens to be (which varies and is often a lower/cheaper tier than users
# expect).
DEFAULT_REASONING_EFFORT = ReasoningEffort.HIGH.value


def validate_reasoning_effort(value: str | None) -> str | None:
    """Shared Pydantic/manual validator for the platform ``reasoningEffort`` field.

    ``None`` (absent) is always valid — "let the provider/model decide". Any
    non-``None`` value must be one of ``REASONING_EFFORT_VALUES``.
    """
    if value is not None and value not in REASONING_EFFORT_VALUES:
        # Not the value: this message reaches the 400 body, which Node logs and shows.
        raise ValueError(f"Invalid reasoningEffort. Must be one of: {', '.join(sorted(REASONING_EFFORT_VALUES))}.")
    return value
