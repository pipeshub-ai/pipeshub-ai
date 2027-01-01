"""The memory projector's host in the harness worker (MEM-V2 V1.3): the wake-up consumer and the reconcile round.

Its search (``MemoryIndexHost.searcher``) also serves the pre-run packet and ``recall_memories``, in the worker and in the
query service's inline claimer (memory v2 B1i), which builds the same host but never projects: no consumer, no round.

Why the worker: memory is a harness feature, the worker already holds the worker credential its authority reads Node
with, and its PostgreSQL login (connectors) already has the watermark keys. On pgvector its vector store connects as the
indexing login (``process_monitor.sh``, ``use_indexing_vector_login``): the vector store's write functions admit that one writer
role. It connects the vector store and the embedding model only when it first has an org to project, as a run's first need does (P0.9).

Only orgs whose agent harness is on (the server switch and the org's Labs flag) get new entries. An org whose harness is off
still has the entries of its deleted chats and people removed, by wake-ups and by the round (``MemoryRemover``). A deleted
org has all its entries removed by the round, from its deleted record on: that does not wait for the org purge. The index
is the deployment's one memory collection, embedded with the deployment's default embedding model; a model change resets it
(``model_change.py``) and the round refills it.
"""

from __future__ import annotations

import asyncio
import random
from typing import TYPE_CHECKING, Any

from app import edition
from app.config.constants.service import config_node_constants
from app.core.org_context import for_org, system
from app.modules.memory_index.index import MemoryIndex
from app.modules.memory_index.projector import (
    MemoryProjector,
    MemoryRemover,
    PassResult,
)
from app.modules.memory_index.search import MemorySearch
from app.modules.memory_index.wakeup import MemoryWakeUpHandler
from app.modules.memory_index.watermarks import ProjectionWatermarks
from app.services.featureflag.platform_settings import is_agent_harness_on
from app.services.model_identity.principal import service_principal
from app.services.model_identity.runtime import call_scope
from app.services.model_identity.workload import Workload
from app.services.vector_db.collection_epoch import CollectionEpochs
from app.services.vector_db.collections import FIXED_NAME_TYPES
from app.services.vector_db.org_delete import count_fixed_name_points, delete_filtered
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
        self.client = embeddings
        self.model = model
        self.dimension = dimension

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [list(v) for v in await self.client.aembed_documents(list(texts))]

    async def embed_query(self, text: str) -> list[float]:
        return list(await self.client.aembed_query(text))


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
        self._built: tuple[ConfiguredMemoryEmbedder, MemoryProjector, MemorySearch] | None = None
        self._lock = asyncio.Lock()

    async def _model(self, *, use_cache: bool = True) -> str:
        ai_models = await self._config.get_config(config_node_constants.AI_MODELS.value, use_cache=use_cache, raise_on_error=True)
        configs = (ai_models or {}).get("embedding") or []
        chosen = next((c for c in configs if c.get("isDefault", False)), configs[0] if configs else None)
        return embedding_identity(chosen) or "default"

    async def _stored_model(self) -> str:
        """Read the configured embedding model straight from the config store (bypassing local cache)."""
        return await self._model(use_cache=False)

    async def _projector(self) -> MemoryProjector:
        return (await self._build())[1]

    async def searcher(self) -> MemorySearch:
        """The search over the index the projector writes, with its embedder and BM25 (memory v2 B1's pre-run packet)."""
        return (await self._build())[2]

    async def _build(self) -> tuple[ConfiguredMemoryEmbedder, MemoryProjector, MemorySearch]:
        retrieval = await self._retrieval()
        # The retrieval service's client follows the configuration (a new key or endpoint builds a new one), so it is asked
        # for every time. The model it serves is read before and after: a default changed in between is read again, so a
        # client is never labelled with another model's name.
        for _ in range(3):
            model = await self._model()
            embeddings = await retrieval.get_embedding_model_instance()
            if await self._model() == model:
                break
        else:
            raise RuntimeError("the default embedding model kept changing")
        if embeddings is None:
            raise RuntimeError("no embedding model")
        async with self._lock:
            if self._built is not None and self._built[0].model == model:
                self._built[0].client = embeddings  # same model, maybe new credentials: same vectors, current client
                return self._built
            [probe] = await embeddings.aembed_documents(["dimension probe"])
            index = self._index(retrieval)
            sparse = await self._sparse() if self._sparse is not None and index.keeps_sparse else None
            embedder = ConfiguredMemoryEmbedder(embeddings, model, len(probe))
            projector = MemoryProjector(
                index, self._authority, embedder, ProjectionWatermarks(self._config), self._logger, sparse=sparse,
                configured_model=self._stored_model,
            )
            self._built = (embedder, projector, MemorySearch(index, embedder, self._logger, sparse))
            return self._built

    def _index(self, retrieval: Any) -> MemoryIndex:  # noqa: ANN401 - RetrievalService
        return MemoryIndex(
            retrieval.vector_db_service,
            retrieval.collection_registry,
            CollectionEpochs(self._config, self._logger),
            ProjectionWatermarks(self._config),
        )

    async def _remover(self) -> MemoryRemover:
        return MemoryRemover(self._index(await self._retrieval()), self._authority, self._logger)

    async def _on(self, org_id: str) -> bool:
        with for_org(org_id, job="memory_projection"):
            return await is_agent_harness_on(self._config)

    def _as_indexing(self, org_id: str) -> call_scope:
        """Embedding calls are background work of the org, sent under PipesHub's service identity (llm-gateway-identity.md)."""
        return call_scope(service_principal(_SERVICE, org_id), Workload.INDEXING, config_service=self._config)

    async def catch_up(self, org_id: str, partition: PartitionKey) -> PassResult:
        """The wake-up handler's projector: an org without the harness only has what is gone removed."""
        # A wake-up is a hint (unsigned while ENVELOPE_SIGN is off): a partition Node never marked costs this one read, and
        # no call scope, embedder, dimension probe or state.
        feed = await self._authority.changes_since(org_id, partition, 0)
        if feed is not None and feed.seq == 0:
            return PassResult(complete=True)
        if not await self._on(org_id):
            return await (await self._remover()).catch_up(org_id, partition)
        async with self._as_indexing(org_id):
            return await (await self._projector()).catch_up(org_id, partition)

    async def round(self) -> None:
        """One round over every org the index may hold points of: a reconcile where the harness is on, a removal of what is gone
        where it is off, and of everything where the org is deleted. A failure is logged, once, and an org's own never stops the
        others; without both lists nothing is deleted and nothing indexed."""
        try:
            # Node's orgs, and the orgs the index holds watermarks for (a deleted org's rows are gone from Node before its
            # points are): only an org's own pass removes its points.
            with system("memory_projection"):
                orgs = set(await self._authority.orgs())
                if not edition.settings_kept_per_org():
                    orgs |= await ProjectionWatermarks(self._config).orgs()
                deleted = set(await self._authority.deleted_orgs())
        except Exception as e:
            log_failure(self._logger, "memory_index.round_failed", e, include_error_text=False)
            return
        for org in sorted(deleted):
            try:
                await self._clear_deleted(org)
            except Exception as e:  # its entries are still counted next round, which tries again
                log_failure(self._logger, "memory_index.deleted_org_not_cleared", e, include_error_text=False, org_id=org)
        for org in sorted(orgs - deleted):
            try:
                # The org's own settings (its harness switch, its models) are read as that org.
                with for_org(org, job="memory_projection"):
                    if await self._on(org):
                        async with self._as_indexing(org):
                            await (await self._projector()).tick([org])
                    else:
                        await (await self._remover()).tick([org])
            except Exception as e:
                log_failure(self._logger, "memory_index.round_failed", e, include_error_text=False, org_id=org)

    async def _clear_deleted(self, org_id: str) -> None:
        """Delete every entry of a deleted org, by its exact id. The org's chats may still be stored and an operator may restore
        it, so its watermarks are outdated too: the first round after a restore indexes it whole. They are outdated before the
        delete, so one cut short leaves none that vouches for points that are gone, and again after it, for a pass of an org
        restored meanwhile. The generation is never left in progress, which no round of a restored org would finish."""
        retrieval = await self._retrieval()
        registry, vector_db, index = retrieval.collection_registry, retrieval.vector_db_service, self._index(retrieval)
        with for_org(org_id, job="memory_projection"):
            if not await count_fixed_name_points(org_id, registry, vector_db):
                return
        with system("memory_projection"):
            if org_id not in await self._authority.deleted_orgs():
                return  # restored since the round listed it
        with for_org(org_id, job="memory_projection"):
            await index.finish_reset(org_id)
            try:
                await delete_filtered(self._logger, org_id, registry, vector_db, types=FIXED_NAME_TYPES)
            finally:
                await index.finish_reset(org_id)
            if left := await count_fixed_name_points(org_id, registry, vector_db):
                raise RuntimeError(f"{left} memory entries of a deleted org are left")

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

    async def stop(self, consumer: Any, tasks: Sequence[asyncio.Task[object]], logger: logging.Logger) -> None:  # noqa: ANN401 - a broker consumer
        """Each step runs even when the one before it raised: a round still running must not outlive the authority's client."""
        try:
            if consumer is not None:
                await consumer.stop()
        except Exception as e:
            log_failure(logger, "memory_index.consumer_stop_failed", e, include_error_text=False)
        for task in tasks:
            _ = task.cancel()
        _ = await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await self.authority.aclose()
        except Exception as e:
            log_failure(logger, "memory_index.authority_close_failed", e, include_error_text=False)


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
