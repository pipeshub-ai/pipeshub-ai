"""Which reranker a mode's ``rerankerClass`` means, and the client for it.

``cpu_small`` is the built-in embedding server's ``/v1/rerank`` with the small English cross-encoder. Every other
class has no reranker in this build: ``admin`` (cloud) keeps today's search, which reranks nothing, and the GPU
classes keep the retrieval order until a model server for them is added.

Outside the Private modes a deployment may name one hosted rerank service in its environment
(``standard_reranker``); it is used only while the Labs flag ``ENABLE_SEARCH_RERANK`` is on.
"""

from __future__ import annotations

import functools
import logging
import os
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

import httpx

from app.config.constants.ai_models import DEFAULT_EMBEDDING_SERVER_URL
from app.modules.reranker.http_reranker import HttpReranker
from app.modules.reranker.local_model import CPU_RERANKER_MODEL
from app.modules.reranker.wire_formats import CohereWireFormat, VoyageWireFormat
from app.utils.model_egress import (
    VettedAsyncBackend,
    env_proxy_applies,
    guarded_async_client,
)

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.modules.reranker.interface import IReranker

logger = logging.getLogger(__name__)

CPU_RERANKER_CLASS: Final = "cpu_small"
# The client's own bound; the evidence cut waits less and falls back to the retrieval order first.
_HTTP_TIMEOUT_S: Final = 10.0

# The deployment's hosted rerank service for the standard (cloud) mode. Used only when URL and model are both set.
RERANKER_URL_ENV: Final = "RERANKER_URL"
RERANKER_MODEL_ENV: Final = "RERANKER_MODEL"
RERANKER_API_KEY_ENV: Final = "RERANKER_API_KEY"
RERANKER_WIRE_FORMAT_ENV: Final = "RERANKER_WIRE_FORMAT"
_WIRE_FORMATS: Final = {"cohere": CohereWireFormat, "voyage": VoyageWireFormat}
# What the placement rule and the AI-mode guard are asked about: a model type no table lists as local, so a Private
# mode always refuses it.
STANDARD_RERANKER_TYPE: Final = "reranker"


def builtin_rerank_url() -> str:
    base = os.getenv("EMBEDDING_SERVER_URL", DEFAULT_EMBEDDING_SERVER_URL).rstrip("/").removesuffix("/v1")
    return f"{base}/v1/rerank"


def builtin_client(url: str, timeout: float) -> httpx.AsyncClient:
    """A client for the deployment's own embedding server: no redirects, and every address it dials is checked
    when it connects. Private addresses are allowed, as for the embedding calls to the same server; link-local and
    cloud metadata addresses never are. In a Private mode the per-request locality guard runs before anything is
    sent, as on every model client."""
    from app.ai_mode.guard import guard_http_client
    from app.utils.embedding_server_client import embedding_server_auth_headers

    client = httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, trust_env=False, headers=embedding_server_auth_headers(),
    )
    pool = client._transport._pool  # type: ignore[attr-defined]
    pool._network_backend = VettedAsyncBackend(pool._network_backend, allow_private=True)
    guard_http_client(client, "embedding", "default", {"configuration": {}})
    return client


def reranker_for_class(reranker_class: str, config_service: ConfigurationService) -> IReranker | None:
    if reranker_class != CPU_RERANKER_CLASS:
        return None

    async def allowed() -> None:
        # The org's placement rule, as for every model call: the built-in server counts as running inside PipesHub,
        # and its rerank route is the embedding server's, so it is checked as that server's model type.
        from app.utils.llm import require_placement

        await require_placement(
            config_service, "default", {"configuration": {}}, what="reranker", model_type="embedding",
        )

    return HttpReranker(
        url=builtin_rerank_url(),
        model=CPU_RERANKER_MODEL,
        wire_format=CohereWireFormat(),
        timeout_seconds=_HTTP_TIMEOUT_S,
        allowed=allowed,
        client_factory=builtin_client,
    )


@functools.cache
def _note_cleartext_refused(host: str) -> None:
    # Once per host, as this is read on every search. The host only: the rest of a URL can carry a secret.
    logger.warning(
        "RERANKER_URL is not used: without https:// the reranker at %r must be a local or private address reached "
        "directly, not through HTTP(S)_PROXY. Search results are not reranked.", host,
    )


def _is_https(url: str) -> bool:
    try:
        return urlsplit(url).scheme.lower() == "https"
    except ValueError:
        return False


def _may_carry_passages(url: str) -> bool:
    """Whether the question, the passages and the key may be sent to ``url``: always over https; in cleartext only
    to this machine or a private network (``endpoint_is_local`` reads the URL's text), and never by way of a proxy,
    which would look the name up itself."""
    from app.ai_mode.locality import endpoint_is_local

    if _is_https(url) or (endpoint_is_local(url) and not env_proxy_applies(url)):
        return True
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    _note_cleartext_refused(host or "<unreadable>")
    return False


def standard_reranker(config_service: ConfigurationService) -> IReranker | None:
    """The hosted rerank service the deployment's environment names, or None when it names none (no URL, no model,
    a wire format this build does not speak, or a cleartext URL to a public host). Passages sent to it leave the
    deployment."""
    url = (os.getenv(RERANKER_URL_ENV) or "").strip()
    model = (os.getenv(RERANKER_MODEL_ENV) or "").strip()
    wire_format = _WIRE_FORMATS.get((os.getenv(RERANKER_WIRE_FORMAT_ENV) or "cohere").strip().lower())
    if not url or not model or wire_format is None or not _may_carry_passages(url):
        return None
    entry = {"provider": STANDARD_RERANKER_TYPE, "configuration": {"endpoint": url, "model": model}}

    async def allowed() -> None:
        # The org's placement rule and, beside it, the Private-mode locality check, as for every external model call.
        from app.utils.llm import require_placement

        await require_placement(
            config_service, STANDARD_RERANKER_TYPE, entry, model, what="reranker", model_type=STANDARD_RERANKER_TYPE,
        )

    def client(endpoint: str, timeout: float) -> httpx.AsyncClient:
        from app.ai_mode.guard import (
            EndpointNotPrivate,
            _install_dial_guard,
            guard_http_client,
        )

        guarded = guarded_async_client(endpoint, timeout=timeout)
        # A name only looks local: in cleartext, every address it resolves to must be, or nothing is sent.
        if not _is_https(endpoint) and not _install_dial_guard(guarded):
            raise EndpointNotPrivate("the reranker's connections cannot be checked")
        # Read per call, so a rotated key needs no restart; only ever a header, never part of an error or a log line.
        if key := (os.getenv(RERANKER_API_KEY_ENV) or "").strip():
            guarded.headers["Authorization"] = f"Bearer {key}"
        # A client that outlives a switch to a Private mode sends nothing: the guard refuses every request then.
        guard_http_client(guarded, STANDARD_RERANKER_TYPE, STANDARD_RERANKER_TYPE, entry)
        return guarded

    return HttpReranker(
        url=url, model=model, wire_format=wire_format(), timeout_seconds=_HTTP_TIMEOUT_S,
        allowed=allowed, client_factory=client,
    )
