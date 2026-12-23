"""The memory projector's host in the harness worker (MEM-V2 V1.3): the wake-up consumer and the reconcile round.

Why the worker: memory is a harness feature, the worker already holds the worker credential its authority reads Node
with, and its PostgreSQL login (connectors) already has the watermark keys. It connects the vector store and the
embedding model only when it first has an org to project, as a run's first need does (P0.9).

Only orgs whose agent harness is on (the server switch and the org's Labs flag) are projected: a wake-up of another org
is acknowledged and dropped, and the round skips it. The index is the deployment's one memory collection, embedded with
the deployment's default embedding model; a model change resets it (``model_change.py``) and the round refills it.
"""

from __future__ import annotations

import asyncio
import random
from typing import TYPE_CHECKING, Any

from app.config.constants.service import config_node_constants
from app.core.org_context import for_org
from app.modules.memory_index.index import MemoryIndex
from app.modules.memory_index.projector import MemoryProjector, PassResult
from app.modules.memory_index.wakeup import MemoryWakeUpHandler
from app.modules.memory_index.watermarks import ProjectionWatermarks
from app.services.featureflag.platform_settings import is_agent_harness_on
from app.services.model_identity.principal import service_principal
from app.services.model_identity.runtime import call_scope
from app.services.model_identity.workload import Workload
from app.services.vector_db.collection_epoch import CollectionEpochs
from app.utils.error_class import log_failure
from app.utils.llm import embedding_identity

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable, Sequence

    from app.modules.memory_index.items import PartitionKey
    from app.modules.memory_index.node_authority import NodeMemoryAuthority
    from app.services.messaging.config import StreamMessage

_SERVICE = "memory-index"
# The round looks for due partitions hourly; each partition's full pass is due once a period (daily by default).
ROUND_INTERVAL_S = 3600.0
# Several workers start together after a deploy: the first round of each waits a random part of this.
FIRST_ROUND_JITTER_S = 300.0


class ConfiguredMemoryEmbedder:
    """``MemoryEmbedder`` over the deployment's default embedding model (LangChain ``Embeddings``)."""

    def __init__(self, embeddings: Any, model: str, dimension: int) -> None:  # noqa: ANN401 - LangChain Embeddings
        self._embeddings = embeddings
        self.model = model
        self.dimension = dimension

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [list(v) for v in await self._embeddings.aembed_documents(list(texts))]


class MemoryIndexHost:
    """Builds the projector on first use and again when the embedding model changes; routes wake-ups and rounds to it."""

    def __init__(
        self,
        *,
        retrieval: Callable[[], Awaitable[Any]],
        config_service: Any,  # noqa: ANN401 - ConfigurationService
        authority: NodeMemoryAuthority,
        logger: logging.Logger,
        sparse: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self._retrieval = retrieval
        self._config = config_service
        self._authority = authority
        self._logger = logger
        self._sparse = sparse
        self._built: tuple[str, MemoryProjector] | None = None
        self._lock = asyncio.Lock()

    async def _projector(self) -> MemoryProjector:
        retrieval = await self._retrieval()
        ai_models = await self._config.get_config(config_node_constants.AI_MODELS.value, use_cache=True, raise_on_error=True)
        configs = (ai_models or {}).get("embedding") or []
        chosen = next((c for c in configs if c.get("isDefault", False)), configs[0] if configs else None)
        model = embedding_identity(chosen) or "default"
        async with self._lock:
            if self._built is not None and self._built[0] == model:
                return self._built[1]
            embeddings = await retrieval.get_embedding_model_instance()
            if embeddings is None:
                raise RuntimeError("no embedding model")
            [probe] = await embeddings.aembed_documents(["dimension probe"])
            index = MemoryIndex(
                retrieval.vector_db_service,
                retrieval.collection_registry,
                CollectionEpochs(self._config, self._logger),
                ProjectionWatermarks(self._config),
            )
            sparse = await self._sparse() if self._sparse is not None and index.keeps_sparse else None
            projector = MemoryProjector(
                index, self._authority, ConfiguredMemoryEmbedder(embeddings, model, len(probe)),
                ProjectionWatermarks(self._config), self._logger, sparse=sparse,
            )
            self._built = (model, projector)
            return projector

    async def _on(self, org_id: str) -> bool:
        with for_org(org_id, job="memory_projection"):
            return await is_agent_harness_on(self._config)

    def _as_indexing(self, org_id: str) -> call_scope:
        """Embedding calls are background work of the org, sent under PipesHub's service identity (llm-gateway-identity.md)."""
        return call_scope(service_principal(_SERVICE, org_id), Workload.INDEXING, config_service=self._config)

    async def catch_up(self, org_id: str, partition: PartitionKey) -> PassResult:
        """The wake-up handler's projector: an org without the harness is acknowledged and left alone."""
        if not await self._on(org_id):
            return PassResult(complete=True)
        async with self._as_indexing(org_id):
            return await (await self._projector()).catch_up(org_id, partition)

    async def round(self) -> None:
        """One reconcile round over the orgs the parts registry holds whose harness is on. A failure is logged, once."""
        try:
            orgs = [org for org in await self._authority.orgs() if await self._on(org)]
            for org in orgs:
                async with self._as_indexing(org):
                    await (await self._projector()).tick([org])
        except Exception as e:
            log_failure(self._logger, "memory_index.round_failed", e, include_error_text=False)

    def wake_up_handler(self) -> Callable[[StreamMessage], Awaitable[bool]]:
        return MemoryWakeUpHandler(self, self._logger)  # type: ignore[arg-type]  # routes to the current projector

    async def run(self, stopped: asyncio.Event, *, first_wait_s: float | None = None) -> None:
        """Rounds until ``stopped``: the first after a random part of ``FIRST_ROUND_JITTER_S``, then hourly.

        shortcut: every worker runs the round; passes are idempotent and a partition one worker just passed is not due for
        the next, so the cost is an extra listing at most. Take a leader lease once a deployment runs many workers.
        """
        wait = random.uniform(0, FIRST_ROUND_JITTER_S) if first_wait_s is None else first_wait_s
        while True:
            try:
                await asyncio.wait_for(stopped.wait(), timeout=wait)
                return
            except TimeoutError:
                pass
            await self.round()
            wait = ROUND_INTERVAL_S


class MemoryIndexServices:
    """The host and the authority client it reads with (closed when the worker stops)."""

    def __init__(self, host: MemoryIndexHost, authority: NodeMemoryAuthority) -> None:
        self.host = host
        self.authority = authority


def memory_index_host(
    services: Any,  # noqa: ANN401 - HarnessServices
    run_services: Any,  # noqa: ANN401 - ContainerServices
    credentials: Any,  # noqa: ANN401 - the worker credential source
    logger: logging.Logger,
) -> MemoryIndexServices:
    """The worker's memory projector host: nothing is connected until its first wake-up or round."""
    from app.harness.inline import node_state_url
    from app.modules.memory_index.node_authority import NodeMemoryAuthority
    from app.services.vector_db.sparse_embeddings import get_default_sparse_embedder

    authority = NodeMemoryAuthority(base_url=node_state_url(), credentials=credentials)
    host = MemoryIndexHost(
        retrieval=run_services.retrieval_service,
        config_service=services.config_service(),
        authority=authority,
        logger=logger,
        sparse=get_default_sparse_embedder,
    )
    return MemoryIndexServices(host, authority)
