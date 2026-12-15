"""Which reranker a mode's ``rerankerClass`` means, and the client for it.

``cpu_small`` is the built-in embedding server's ``/v1/rerank`` with the small English cross-encoder. Every other
class has no reranker in this build: ``admin`` (cloud) keeps today's search, which reranks nothing, and the GPU
classes keep the retrieval order until a model server for them is added.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Final

import httpx

from app.config.constants.ai_models import DEFAULT_EMBEDDING_SERVER_URL
from app.modules.reranker.http_reranker import HttpReranker
from app.modules.reranker.local_model import CPU_RERANKER_MODEL
from app.modules.reranker.wire_formats import CohereWireFormat
from app.utils.model_egress import VettedAsyncBackend

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.modules.reranker.interface import IReranker

CPU_RERANKER_CLASS: Final = "cpu_small"
# The client's own bound; the evidence cut waits less and falls back to the retrieval order first.
_HTTP_TIMEOUT_S: Final = 10.0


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
