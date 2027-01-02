"""EntityVectorStore — provider-agnostic indexing of knowledge graph entities.

Entities (categories, topics, departments, people, record groups, connectors)
are stored in a dedicated ``entities`` vector collection, separate from the
``records`` document collection.  Each entity point has:

  page_content  = "<name>"  (aliases are payload only — EntityRecord.embedding_text)
  metadata      = EntityRecord.to_vector_payload()  (slim — see models.entities)
  connectorIds / recordGroupIds = top-level payload siblings of metadata, not
                                  nested in it (mirrors the records
                                  collection's VectorChunkPayload) — see
                                  ``upsert_entities_batch``.

The deterministic point ID is derived from ``orgId:entityType:entityId`` via
UUID5 so that re-upserts are idempotent without a prior delete.

Reference counting / provenance (which connectors reference an entity, how
many records link to it) is owned by the graph DB, not this vector index —
this store is a disposable search projection that can be rebuilt from the
graph. Connector-disconnect cleanup here
scrolls only the points scoped to that connector (top-level ``connectorIds``
+ ``metadata.orgId``, the same bound a single filtered delete would use) and
shrinks each one's membership rather than deleting it outright, since a
taxonomy/record-group entity can be shared with another still-live
connector — see ``delete_entities_by_connector``.

Membership arrays (``connectorIds``, ``recordGroupIds``) are merged, not
replaced. The same entity point is shared by every record that references it
(deterministic ID above), but each caller only knows about the one record it
currently has in hand — a plain payload overwrite would leave the point
remembering only the last writer's single group/connector instead of the
union across all of them. See ``_merge_membership`` and the per-entity lock
in ``_entity_lock``.

That lock is keyed by ``(event loop, entity)``, so it serialises writers only
within one loop of one process. It does not cover the two cases that occur in
practice: indexing runs some work on the main loop and some on a worker-thread
loop, which take different locks for the same entity, and separate indexing
workers hold separate instances entirely. Either pair can merge against the
same stale read and drop one another's membership. Search tolerates that:
membership only narrows recall, and every hit is checked against the graph.
The one irreversible step is connector cleanup deleting a point that merely
looks exclusive, so it asks the graph first (``membership_lookup``); the
lost membership itself is restored when the affected record is reindexed.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import re
import time
import uuid
import weakref
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Any

from app import platform_events
from app.config.constants.ai_models import fallback_embedding_model
from app.config.constants.arangodb import QdrantCollectionNames
from app.config.constants.service import config_node_constants
from app.core import org_context
from app.core.org_context import spawn_detached
from app.exceptions.indexing_exceptions import (
    EmbeddingModelUnavailableError,
    VectorStoreError,
)
from app.models.entities import ENTITY_FACET_FIELDS
from app.modules.indexing.embed_resume import POINT_PRECISION
from app.modules.retrieval import degraded_notice
from app.services.llm_gateway.embedding_gateway import get_embedding_gateway
from app.services.messaging.precision_flip import PrecisionFlip
from app.services.messaging.work_hold import embedding_held
from app.services.vector_db.collection_epoch import POINT_EPOCH, Fence
from app.services.vector_db.collection_pin import (
    FP32,
    INT8,
    STAMP_TAG,
    CollectionPinStore,
)
from app.services.vector_db.collection_registry import (
    sets_ollama_dimension,
    width_scope,
)
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    EMBED_EPOCH_FIELD,
    EMBED_PRECISION_FIELD,
    RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db.models import (
    FilterExpression,
    ScrollWindowExceededError,
    SearchResult,
    VectorPoint,
    VectorWriteNotCompleted,
)
from app.services.vector_db.precision_guard import (
    UNCONFIRMED_WRITE,
    PrecisionGuard,
    PrecisionUnreadable,
)
from app.services.vector_db.rebuild_state import (
    RebuildJobLock,
    redis_from_config_service,
)
from app.services.vector_db.search_retry import (
    query_nearest_points_with_retry,
    store_unavailable,
)
from app.services.vector_db.sparse_embeddings import (
    SparseEmbedder,
    get_default_sparse_embedder,
)
from app.services.vector_db.storage_layout import new_collection_config
from app.utils.aimodels import INDEXING_SDK_RETRIES, embedding_client_key
from app.utils.embedding_model_name import same_embedding_model
from app.utils.embedding_server_client import EmbeddingServerEmbeddings
from app.utils.error_class import error_text, log_failure
from app.utils.llm import (
    LLMUnavailableError,
    build_embeddings,
    require_embeddings_placement,
)
from app.utils.query_instruction import instruct_query

if TYPE_CHECKING:
    import logging

    from app.config.configuration_service import ConfigurationService
    from app.models.entities import EntityRecord
    from app.services.vector_db.interface.vector_db import IVectorDBService
    from app.services.vector_db.models import ScrollResult, VectorCollectionInfo

# (entity refs) -> {(type, id): {"connectorIds": [...], "recordGroupIds": [...]}},
# from the graph; see IGraphDBProvider.get_taxonomy_entity_membership.
MembershipLookup = Callable[
    [list[dict[str, str]]], Awaitable[dict[tuple[str, str], dict[str, list[str]]]]
]
# (entity refs) -> {(type, id)} no live record reaches, from the graph; see
# IGraphDBProvider.get_unreached_taxonomy_entities.
UnreachedLookup = Callable[[list[dict[str, str]]], Awaitable[set[tuple[str, str]]]]


class _MembershipReadError(Exception):
    """The stored membership for an entity could not be read.

    Distinct from "this entity has no point yet": the caller must skip the
    write rather than treat the entity as new. See ``_fetch_existing_states``.
    """


_ENTITIES_COLLECTION = QdrantCollectionNames.ENTITIES.value


class _Page(Enum):
    """What connector cleanup did with one scrolled page."""

    CHANGED = "changed"
    ALREADY_DONE = "already_done"  # every point gone or already stripped
    NO_ENTITIES = "no_entities"  # only points without an entity id or type


# Ids of unwritten entities named in one warning; the count is always given.
_LOGGED_FAILED_IDS = 20


@dataclass
class EntityWriteOutcome:
    """What one ``upsert_entities_batch`` call did, one count per entity."""

    written: int = 0
    # The vector was kept: only membership or facet fields were written.
    membership_only: int = 0
    unchanged: int = 0
    skipped: int = 0
    failed: int = 0


@dataclass(frozen=True)
class EntitySearchPass:
    """The membership one search pass is filtered to. ``org_wide`` allows a
    pass with no ids, which searches the whole org (every hit must then be
    checked against the graph)."""

    record_group_ids: frozenset[str] = frozenset()
    connector_ids: frozenset[str] = frozenset()
    org_wide: bool = False


@dataclass(frozen=True)
class EntityFacetRequest:
    """One extra request of every pass: points of ``entity_type`` whose facet
    fields (``EntityRecord.facets``) hold one of the values given for each, of
    ``connector_ids`` when given. No facets is every point of the type."""

    entity_type: str
    facets: tuple[tuple[str, tuple[str, ...]], ...] = ()
    connector_ids: frozenset[str] | None = None


@dataclass(frozen=True)
class EntityPointRef:
    """Which graph node an entity point projects; see ``page_entity_points``."""

    entity_type: str
    entity_id: str
    level: str | None = None

_CONFIDENCE_THRESHOLD = 0.0

# A failed initialisation (embedding endpoint down, dimension mismatch) is not
# retried for this long, so every caller does not re-send a probe embedding.
_INIT_RETRY_SECONDS = 30.0
# The embedding config is read from ConfigurationService's in-memory cache,
# which a change notification clears. Past this age it is read from the store
# anyway, so a missed notification delays a model change by at most this long.
_CONFIG_RECHECK_SECONDS = 60.0
# How long the index width is reused before an Ollama client is compared with it again.
_WIDTH_RECHECK_SECONDS = 30.0
# Times connector cleanup writes one point before giving up on it: a write
# that does not take leaves the point needing the same write again.
_CLEANUP_WRITE_ATTEMPTS = 2

_QUERY_VECTOR_CACHE_SIZE = 64
# Hits fetched per candidate wanted, so skipped hits do not shorten the list.
_CANDIDATE_OVERFETCH = 2

# Metadata key recording which model embedded the point (``embedding_fingerprint``).
EMBEDDING_MODEL_FIELD = "embeddingModel"

# The point holding ``EntityVectorStore.collection_stamp``. Entity point ids
# are derived from "org:type:id", which this name cannot be.
_STAMP_POINT_ID = str(uuid.uuid5(uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8"), "entity-index-stamp"))
_STAMP_FIELD = "indexStamp"

# Every drop and re-create of a collection, by any replica, runs under a
# Redis lock: the vector stores delete by name only, so a replica acting on a
# stale read would otherwise drop a collection another had just recreated and
# written to. Long enough for one drop and create; a holder that dies frees it.
_RECREATE_LOCK_SECONDS = 120
# Entity writes are batches of at most 64 points, about 1 MB at 3,072 dimensions, yet the WAL of a 32 MB collection
# took 66.6 MB of a 117.5 MB entities collection (3,350 points). Fixed when the collection is created.
_WAL_CAPACITY_MB = 8
# Finding the model a collection was written with pages past points that
# predate the field, which scroll first on OpenSearch and Redis.
_MODEL_PROBE_PAGE = 500


def _recreate_lock_key(collection: str) -> str:
    """One lock per collection, so recreating one org's never blocks another's."""
    return f"entity_collection:recreate:{collection}"


_STRING_METADATA_FIELDS = (
    "entityId", "entityType", "orgId", "name", "canonicalName", "domain", "typeCategory", "level",
    "kind", *ENTITY_FACET_FIELDS,
    EMBEDDING_MODEL_FIELD,
)


def _as_text(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _embedding_configs(ai_models: object) -> list[dict[str, Any]] | None:
    configs = ai_models.get("embedding") if isinstance(ai_models, dict) else None
    return configs or None


def _entity_metadata(payload: dict[str, Any] | None) -> dict[str, Any]:
    """``payload``'s metadata with its string fields as strings.

    Redis keeps every hash field as a string and guesses the type back on
    read, so subcategory level "1" comes back as 1 and a topic named "2024"
    as 2024; compared against strings, those never match.
    """
    meta = dict((payload or {}).get("metadata") or {})
    for field_name in _STRING_METADATA_FIELDS:
        value = meta.get(field_name)
        if value is not None and not isinstance(value, str):
            meta[field_name] = _as_text(value)
    aliases = meta.get("aliases")
    if isinstance(aliases, list):
        meta["aliases"] = [_as_text(a) for a in aliases if a is not None]
    return meta


def _type_groups(
    entity_types: list[str] | None,
    *,
    by_kind: bool = False,
    include_named: bool = True,
) -> list[tuple[str | list[str] | None, str | list[str] | None]]:
    """``(must entityType, must_not entityType)`` per request of a pass:
    record titles apart from everything else when both are wanted.

    ``by_kind`` gives named entities a request of their own, the only one
    that carries the kind filter; no other request may return them.
    """
    from app.models.entities import EntityType

    record = EntityType.RECORD.value
    named = EntityType.NAMED_ENTITY.value
    if not entity_types:
        if by_kind:
            return [(None, [record, named]), ([named], None), (record, None)]
        # "Every type" leaves named entities out while their flag is off, so
        # points a past flag-on period wrote take no candidate slot.
        return [(None, record if include_named else [record, named]), (record, None)]
    others = [t for t in entity_types if t != record]
    groups: list[tuple[str | list[str] | None, str | list[str] | None]] = (
        [(others, None), (record, None)] if record in entity_types and others else [(list(entity_types), None)]
    )
    if not by_kind:
        return groups
    split: list[tuple[str | list[str] | None, str | list[str] | None]] = []
    for must, must_not in groups:
        if isinstance(must, list) and named in must and len(must) > 1:
            split.append(([t for t in must if t != named], must_not))
            split.append(([named], None))
        else:
            split.append((must, must_not))
    return split


def _facet_must(request: EntityFacetRequest) -> dict[str, Any]:
    must: dict[str, Any] = {f"metadata.{facet}": list(values) for facet, values in request.facets}
    if request.connector_ids is not None:
        must[CONNECTOR_IDS_FIELD] = sorted(request.connector_ids)
    return must


class EntityPassHits(list[dict[str, Any]]):
    """One pass's hits. ``full_facet_requests``: the positions in ``facet_requests`` whose request returned as many
    hits as it asked for, or that the store cut short, so points of its filter may rank below what came back."""

    def __init__(self, hits: Iterable[dict[str, Any]] = (), *, full_facet_requests: frozenset[int] = frozenset()) -> None:
        super().__init__(hits)
        self.full_facet_requests = full_facet_requests


def _interleave(groups: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Alternate the groups' hits, first group first, each in its own order."""
    merged: list[dict[str, Any]] = []
    for rank in range(max((len(g) for g in groups), default=0)):
        merged.extend(g[rank] for g in groups if rank < len(g))
    return merged


class _ConfigMovedError(Exception):
    """The stored embedding config is not the one this store is initialising
    for: this process's cached copy is stale, so it must not drop anything."""


class EntityVectorStore:
    """Manages embedding and retrieval of knowledge-graph entities in the
    dedicated ``entities`` vector collection.

    Designed to be a singleton per process (DI Singleton provider) so the
    embedding model and sparse embedder are reused across calls. The model is
    rebuilt when the embedding config changes (``_ensure_initialized``).
    """

    # Set while ``_ensure_initialized(configured_width=True)`` builds the model: the explicit rebuild
    # moves the index to the configured Ollama width; every other path keeps the width it has.
    _adopt_configured_width = False
    # Output width the Ollama client was built to request (None for any other model).
    _client_width: Any = None

    def __init__(
        self,
        logger: logging.Logger,
        config_service: ConfigurationService,
        vector_db_service: IVectorDBService,
        collection_name: str = _ENTITIES_COLLECTION,
        *,
        recreate_on_dimension_mismatch: bool = False,
    ) -> None:
        self.logger = logger
        self.config_service = config_service
        self.vector_db_service = vector_db_service
        self.collection_name = collection_name
        # Only the indexing service sets this: it runs the rebuild that
        # repopulates the collection (app.modules.indexing.entity_index_rebuild).
        # Even there, a mismatched collection that holds entities is dropped
        # only on the rebuild leader's request; see ``_recreate_mismatched``.
        self.recreate_on_dimension_mismatch = recreate_on_dimension_mismatch
        self._model_id = ""
        self._embedding_size = 0

        self._capabilities = vector_db_service.get_capabilities()
        self._dense_embeddings = None
        # The embedding entry the client was built from (``None``: the built-in server), checked again on each use.
        self._embedding_entry: dict[str, Any] | None = None
        # Index width by ``width_scope``, and when it was read; replaced when this process creates a collection.
        self._width_reads: dict[str | None, tuple[float, int | None]] = {}
        self._sparse_embedder: SparseEmbedder | None = None
        self._sparse_lock: asyncio.Lock | None = None
        self._initialized = False
        self._init_failed_at: float | None = None
        self._init_failed_hash: str | None = None
        self._init_lock = asyncio.Lock()
        # One payload-index ensure per collection at a time, keyed with the drops this store has made (see _ensure_payload_indexes).
        self._index_ensures: dict[tuple[str, int, asyncio.AbstractEventLoop], asyncio.Task[None]] = {}
        self._drops = 0
        # A new collection's index placement ({"memory": tier} or {"on_disk": True}), kept with the drop count it was
        # made under until every index exists. Recorded before the collection exists, so every create for it, from
        # whichever ensure (the creator's, a bare one that started first, an init retry), carries it.
        self._pending_placement: dict[str, tuple[int, dict[str, Any]]] = {}
        # ``embedding_client_key`` of the config the model was built from.
        self._config_hash: str | None = None
        self._config_read_at: float | None = None
        self._query_vector_cache: OrderedDict[str, tuple[list[float], Any]] = OrderedDict()
        # Bumped when the model or collection is reset or re-initialised; a
        # query embedded under an older generation is not cached (see
        # ``_query_vectors``) and a write embedded under one is not stored
        # (see ``_upsert_batch``).
        self._generation = 0
        # The collection initialised together with the model. None when
        # ``_collection_name_for`` gives every org its own; those are checked
        # against the model on first use (``_ensure_collection``).
        self._shared_collection: str | None = collection_name
        self._ready_collections: set[str] = set()
        # When each collection's "only the leader recreates it" error was last
        # logged. A per-org collection is checked on every call until the
        # leader recreates it, so the error is rate-limited per collection.
        self._mismatch_reported_at: dict[str, float] = {}

        # Per-entity locks guarding the membership read-merge-write below; see
        # ``_entity_lock``. Weakly held so the map does not grow with every
        # entity ever touched.
        self._entity_locks: "weakref.WeakValueDictionary[tuple[int, str], asyncio.Lock]" = (
            weakref.WeakValueDictionary()
        )
        # Entity keys a delete holds or awaits the locks of, or a write awaits the confirmation of its precision for, and
        # a count bumped as each starts and ends; see ``_delete_locks`` and ``_may_remove``.
        self._deleting: Counter[str] = Counter()
        self._delete_turns = 0

    # ------------------------------------------------------------------
    # Initialisation (lazy, and again when the embedding config changes)
    # ------------------------------------------------------------------

    async def _ensure_initialized(self, *, recreate: bool = False, configured_width: bool = False) -> None:
        """Initialise embeddings and the collection for the configured model.

        Called on every write, search and fingerprint read. It re-reads the
        embedding config (``_read_embedding_config``, normally a cache hit)
        and re-initialises when the config changed, so an admin switching
        model does not leave this process embedding with the old one. A
        config that cannot be read keeps the current model.

        ``recreate`` lets a store built with ``recreate_on_dimension_mismatch``
        drop a collection another model wrote, entities and all. Only the
        rebuild leader passes it (``EntityIndexRebuilder.tick``). It also
        skips the retry window, since the leader is the one that clears the
        mismatch. Without it such a store drops only a collection holding no
        entities (``_recreate_mismatched``).

        ``configured_width`` builds an Ollama model again at its saved
        dimension, even when the settings did not change: only
        ``reset_collection`` passes it (see ``_build_dense_embeddings``). It
        needs the settings to be readable: the target width is in them."""
        read = await self._read_embedding_config()
        if await self._keeps_client(read, recreate=recreate, configured_width=configured_width):
            # A pin saved after the client was built binds it from the next call on (MG-15).
            await require_embeddings_placement(self.config_service, self._embedding_entry)
            return
        async with self._init_lock:
            # Read again: a re-initialisation that held the lock meanwhile may
            # already have a newer config than the one read above.
            read = await self._read_embedding_config()
            if await self._keeps_client(read, recreate=recreate, configured_width=configured_width):
                return
            if read is None:
                raise VectorStoreError(
                    "Entity vector store cannot read the embedding model config",
                    details={"collection": self.collection_name},
                )
            config_hash, embedding_configs = read
            if (
                not recreate
                and self._init_failed_at is not None
                and self._init_failed_hash == config_hash
                and time.monotonic() - self._init_failed_at < _INIT_RETRY_SECONDS
            ):
                raise VectorStoreError(
                    "Entity vector store initialisation failed recently; retrying later",
                    details={"collection": self.collection_name},
                )
            if self._initialized:
                self.logger.info(
                    "Embedding model config changed; re-initialising entity store '%s' (was %s)",
                    self.collection_name, self._fingerprint(),
                )
            self._invalidate()
            self._adopt_configured_width = configured_width
            try:
                await self._init_embeddings(embedding_configs)
                if self._shared_collection is not None:
                    await self._init_collection(
                        self._shared_collection, recreate=recreate and self.recreate_on_dimension_mismatch,
                        config_hash=config_hash,
                    )
            except _ConfigMovedError:
                raise VectorStoreError(
                    "The embedding model config changed while the entity store was initialising; "
                    "it re-reads the config on the next call",
                    details={"collection": self.collection_name},
                ) from None
            except Exception as exc:
                # A plug-in's hold that sent nothing ends at once: no window for it to outlast.
                if not (isinstance(exc, LLMUnavailableError) and exc.requests == 0 and await embedding_held()):
                    self._init_failed_at = time.monotonic()
                    self._init_failed_hash = config_hash
                raise
            finally:
                self._adopt_configured_width = False
                # A write that started while the attributes were being
                # replaced must not land (see ``_upsert_batch``).
                self._generation += 1
            self._init_failed_at = None
            self._init_failed_hash = None
            self._config_hash = config_hash
            self._initialized = True

    def _is_current(self, read: tuple[str, list[dict[str, Any]] | None] | None) -> bool:
        return self._initialized and (read is None or read[0] == self._config_hash)

    async def _keeps_client(
        self, read: tuple[str, list[dict[str, Any]] | None] | None, *, recreate: bool, configured_width: bool,
    ) -> bool:
        """Whether the client built earlier still serves: same settings and, for Ollama, the width the index has now.

        A reset, maybe in another process, changes that width and not the settings. The rebuild leader
        (``recreate``) reads it every time, or it would drop the new index for one at its old client's width."""
        if not self._is_current(read):
            return False
        if configured_width:
            return read is not None and not self._sets_ollama_dimension(read)
        if self._client_width is None or not self._sets_ollama_dimension(read):
            return True
        try:
            width = await self._index_width(live=recreate)
        except Exception as exc:
            if recreate:
                raise
            self.logger.warning("Could not re-check the entity index width: %s", type(exc).__name__)
            return True
        return width is None or width == self._client_width

    async def _index_width(self, *, live: bool) -> int | None:
        """The width the index has, or None when it is missing or does not say. Memoised unless ``live``."""
        org = width_scope(self.vector_db_service)
        while True:
            reads = self._width_reads
            now = time.monotonic()
            held = reads.get(org)
            if not live and held is not None and now - held[0] < _WIDTH_RECHECK_SECONDS:
                return held[1]
            info = await self.vector_db_service.get_collection_info(self.collection_name)
            if reads is self._width_reads:
                width = info.dense_dimension if info.exists else None
                reads[org] = (now, width)
                return width

    @staticmethod
    def _sets_ollama_dimension(read: tuple[str, list[dict[str, Any]] | None] | None) -> bool:
        configs = read[1] if read is not None else None
        return bool(configs) and sets_ollama_dimension(next((c for c in configs if c.get("isDefault")), configs[0]))

    def _invalidate(self) -> None:
        self._initialized = False
        self._generation += 1
        self._query_vector_cache.clear()
        self._ready_collections.clear()

    async def _read_embedding_config(self) -> tuple[str, list[dict[str, Any]] | None] | None:
        """The configured embedding models and their ``embedding_client_key``,
        or None when the config cannot be read."""
        now = time.monotonic()
        fresh = self._config_read_at is None or now - self._config_read_at >= _CONFIG_RECHECK_SECONDS
        if fresh:
            self._config_read_at = now
        try:
            embedding_configs = await self._load_embedding_configs(use_cache=not fresh)
        except Exception as exc:
            self.logger.warning("Could not read the embedding model config: %s", error_text(exc))
            return None
        return embedding_client_key(embedding_configs), embedding_configs

    async def _load_embedding_configs(self, *, use_cache: bool) -> list[dict[str, Any]] | None:
        """The configured embedding models; raises when they cannot be read.
        The model is built from, and its changes are detected on, this one read."""
        ai_models = await self.config_service.get_config(
            config_node_constants.AI_MODELS.value, use_cache=use_cache, raise_on_error=True,
        )
        return _embedding_configs(ai_models)

    async def _reset_if_collection_changed(self, collection: str | None = None) -> None:
        """After a failed search: when the collection no longer has the
        dimension this store initialised with, drop the initialisation so the
        next call re-reads the model config and the collection.

        The indexing service recreates the collection for a new model
        (``recreate_on_dimension_mismatch``); a query or connector service
        initialised before would otherwise send old-model vectors, and fail,
        until it restarts. Checked only on failure, so a healthy search costs
        no extra round trip."""
        collection = collection or self.collection_name
        try:
            info = await self.vector_db_service.get_collection_info(collection)
        except Exception:
            return
        if not (info.exists and info.dense_dimension) or info.dense_dimension == self._embedding_size:
            return
        self.logger.warning(
            "Entity collection '%s' now has dimension %s, this store %s; re-initialising",
            collection, info.dense_dimension, self._embedding_size,
        )
        async with self._init_lock:
            # Checked again: a re-initialisation that held the lock meanwhile
            # may already have the new model, which a reset would undo.
            if info.dense_dimension == self._embedding_size:
                return
            self._invalidate()
            self._init_failed_at = None

    async def collection_exists(self, org_id: str | None = None) -> bool:
        """Whether *org_id*'s entities collection exists. Needs no embeddings.
        Delete paths skip when it is False (nothing to delete), and the chat
        routes hide the entity tools."""
        return await self.vector_db_service.collection_exists(
            self._collection_name_for(org_id or "")
        )

    def _collection_name_for(self, org_id: str) -> str:
        """The collection *org_id*'s entities live in: one shared collection
        here, filtered by ``metadata.orgId``. A subclass can give each org its
        own; every operation resolves its collection through this."""
        return self.collection_name

    async def collection_stamp(self) -> str:
        """A token that identifies this incarnation of the collection.

        Where the provider has no catalog for it, it is a point of its own, so it
        goes when the collection's points go: a collection dropped, recreated or
        emptied from outside (by hand, or by a records rebuild in a release that
        took the entity index along) then has no stamp. A provider that keeps it
        itself (``stamps_in_catalog``, pgvector) loses it only when the collection
        is dropped and created again; emptying the points leaves it, and the
        rebuild is then not triggered by that alone. A missing stamp is set up
        again (``ensure_collection``) and given a new one. The rebuild puts the stamp in its marker: what
        was projected under another stamp is not in this collection, however
        many points indexing has written to it since. One read by id per call.
        For the rebuild leader only (see ``ensure_collection``).

        A store with a collection per org has no shared collection to stamp
        and returns "": each org's collection is checked when the rebuild
        reaches that org (``recreate_stale_collection``)."""
        if self._shared_collection is None:
            return ""
        in_catalog = getattr(self.vector_db_service.get_capabilities(), "stamps_in_catalog", False) is True
        stamp = await self._read_stamp(in_catalog=in_catalog)
        if stamp:
            return stamp
        await self.ensure_collection()
        stamp = await self._ensure_stamp(in_catalog=in_catalog)
        self.logger.info(
            "Entity collection '%s' carried no stamp (it is new, or was dropped, recreated or "
            "emptied from outside); stamped %s, so the rebuild projects the graph into it again",
            self._shared_collection, stamp,
        )
        return stamp

    async def _ensure_stamp(self, *, in_catalog: bool) -> str:
        """Writes a new stamp: to the provider's catalog, or as a point that carries no org, written here and nowhere else
        under the explicit system scope."""
        # Never all digits: Redis hands a numeric string back as a number.
        stamp = f"s{uuid.uuid4().hex[:11]}"
        if in_catalog:
            return await self.vector_db_service.set_collection_stamp(self._shared_collection, stamp)
        unit = [1.0] + [0.0] * (self._embedding_size - 1)
        with org_context.system("entity-collection-stamp"):
            await self.vector_db_service.upsert_points(
                collection_name=self._shared_collection,
                # No orgId and no entityType: no search, sweep or delete matches it.
                points=[VectorPoint(
                    id=_STAMP_POINT_ID, dense_vector=unit, sparse_vector=None,
                    payload={"page_content": "", "metadata": {_STAMP_FIELD: stamp, POINT_PRECISION: STAMP_TAG}},
                )],
            )
        return stamp

    async def _read_stamp(self, *, in_catalog: bool = False) -> str | None:
        if in_catalog:
            return await self.vector_db_service.get_collection_stamp(self._shared_collection)
        try:
            points = await self.vector_db_service.retrieve_points(self._shared_collection, [_STAMP_POINT_ID])
        except Exception:
            # Some backends refuse a read by id from a collection that does
            # not exist; anything else is a read that failed.
            if await self.vector_db_service.collection_exists(self._shared_collection):
                raise
            return None
        for point in points:
            stamp = ((point.payload or {}).get("metadata") or {}).get(_STAMP_FIELD)
            if stamp:
                return _as_text(stamp)
        return None

    async def ensure_collection(self) -> None:
        """Create the collection and its payload indexes where they are missing.

        Initialisation does this once per model, so a collection dropped or
        recreated from outside afterwards would stay as it was left until the
        service restarts. For the rebuild leader only: like initialisation
        with ``recreate``, it drops a collection of another dimension.
        Nothing to do for a store with a collection per org."""
        if self._shared_collection is None:
            return
        for _ in range(2):
            await self._ensure_initialized(recreate=True)
            async with self._init_lock:
                if not self._initialized:
                    raise VectorStoreError(
                        "Entity vector store is re-initialising; the collection is set up when it has",
                        details={"collection": self.collection_name},
                    )
                try:
                    await self._init_collection(
                        self._shared_collection, recreate=self.recreate_on_dimension_mismatch,
                        config_hash=self._config_hash,
                    )
                    return
                except _ConfigMovedError:
                    # This process held a stale model; take the stored one and decide again.
                    self._invalidate()
        raise VectorStoreError(
            "The embedding model config keeps changing; the entity collection is set up on a later call",
            details={"collection": self.collection_name},
        )

    async def existing_collection(self, org_id: str) -> str | None:
        """*org_id*'s collection, or None when it does not exist. For the
        paths that need no embeddings (deletes, paging): never creates one."""
        return self._collection_name_for(org_id) if await self.collection_exists(org_id) else None

    async def _read_collection(self, org_id: str) -> str | None:
        """*org_id*'s collection for a search, or None when it has none.
        Call after ``_ensure_initialized``."""
        name = self._collection_name_for(org_id)
        return name if await self._ensure_collection(name, create=False) else None

    async def _ensure_collection(
        self, name: str, *, create: bool = True, recreate: bool = False,
    ) -> bool:
        """Check ``name`` against the model once per initialisation, creating
        it when ``create``. False when it is missing and was not created.

        The shared collection is always ready (``_ensure_initialized`` set it
        up), so only a per-org collection is ever checked here."""
        if name == self._shared_collection or name in self._ready_collections:
            return True
        async with self._init_lock:
            if name in self._ready_collections:
                return True
            if not self._initialized:
                raise VectorStoreError(
                    "Embedding model changed while preparing the entity collection",
                    details={"collection": name},
                )
            if create or recreate:
                # A replica still on a replaced model must neither create the
                # collection at that model's dimension nor drop one already
                # recreated for the new model.
                await self._raise_if_config_moved(self._config_hash)
            try:
                ready = await self._init_collection(
                    name, recreate=recreate and self.recreate_on_dimension_mismatch, create=create,
                    config_hash=self._config_hash,
                )
            except _ConfigMovedError:
                raise VectorStoreError(
                    "The embedding model config changed while preparing the entity collection; "
                    "it re-reads the config on the next call",
                    details={"collection": name},
                ) from None
            if not ready:
                return False
            self._ready_collections.add(name)
            return True

    async def recreate_stale_collection(self, org_id: str) -> None:
        """Drop and recreate *org_id*'s collection when another model wrote
        it. Rebuild leader only, for the org it is about to project or sweep
        (see ``_ensure_initialized``). Raises instead of dropping without
        ``recreate_on_dimension_mismatch``. Does nothing when the collection
        is missing, or for the shared collection, which
        ``embedding_fingerprint`` handles. A provider with one embedding space
        per org frees the org's space instead (``_free_stale_org_space``)."""
        if getattr(self._capabilities, "spaces_per_org", False) is True:
            await self._free_stale_org_space(org_id)
            return
        if self._collection_name_for(org_id) == self.collection_name:
            return
        await self._ensure_initialized(recreate=True)
        await self._ensure_collection(self._collection_name_for(org_id), create=False, recreate=True)

    async def _free_stale_org_space(self, org_id: str) -> None:
        """Drop *org_id*'s entity points when they alone tie its embedding
        space to another model.

        Such a space takes one model, and a write of another replaces it only
        while the org holds no point, so entity points embedded at the org's
        creation (with the built-in model) would refuse every write and search
        of the model an admin picks afterwards. They are a projection of the
        graph that the rebuild writes again, and its next write re-pins the
        space. Points of any other collection keep the space as it is: the
        embedding-change guard refuses a change while they exist."""
        if not self.recreate_on_dimension_mismatch:
            return
        await self._ensure_initialized(recreate=True)
        vdb, name, fingerprint = self.vector_db_service, self._collection_name_for(org_id), self._fingerprint()
        with org_context.for_org(org_id, job="entity_store"):
            if not await vdb.org_holds_points() or await vdb.org_space_accepts(fingerprint, self._embedding_size, fingerprint):
                return
            if await vdb.org_holds_points(except_collection=name):
                return
            # The model is judged from this process's config cache: after a missed change notification, the points of
            # the model saved since would look stale. Read the stored config, as ``_drop_and_create_under_lock`` does.
            if await self._stored_config_hash() != self._config_hash:
                self._config_read_at = None
                self.logger.info("Entity points of org %s kept: the embedding model config changed; it is re-read on the next call", org_id)
                return
            self.logger.warning(
                "Dropping the entity points of org %s: they tie its embedding space to another model than %s; "
                "the rebuild embeds them again", org_id, fingerprint,
            )
            await vdb.delete_points(name, await vdb.filter_collection(must={"metadata.orgId": org_id}))

    async def _init_embeddings(self, embedding_configs: list[dict[str, Any]] | None = None) -> None:
        if not embedding_configs:
            self._dense_embeddings = await build_embeddings(self.config_service, None)
            self._embedding_entry = None
            self._model_id = f"default:{fallback_embedding_model()}"
        else:
            config = next(
                (c for c in embedding_configs if c.get("isDefault")), embedding_configs[0]
            )
            self._dense_embeddings = await self._build_dense_embeddings(config)
            self._embedding_entry = config
            # get_embedding_model uses the first of a comma-separated list.
            models = str((config.get("configuration") or {}).get("model") or "")
            model = next((m.strip() for m in models.split(",") if m.strip()), "")
            self._model_id = f"{config['provider']}:{model}"

        self._embedding_size = await self._embedding_dimension()

        if self._capabilities.supports_sparse_vectors:
            if self._sparse_lock is None:
                self._sparse_lock = asyncio.Lock()
            async with self._sparse_lock:
                if self._sparse_embedder is None:
                    embedder = await get_default_sparse_embedder()
                    await embedder._ensure_initialized()
                    self._sparse_embedder = embedder

    async def _build_dense_embeddings(self, config: dict[str, Any]) -> Any:  # noqa: ANN401
        self._client_width = None
        if sets_ollama_dimension(config):
            # The entity index has its own lifecycle and can still be at the
            # old width after the record collections have been migrated.
            width = None if self._adopt_configured_width else await self._index_width(live=True)
            if width is not None:
                config = {**config, "configuration": {**config["configuration"], "dimensions": width}}
            self._client_width = config["configuration"]["dimensions"]
        return await build_embeddings(self.config_service, config, sdk_retries=INDEXING_SDK_RETRIES)

    async def _embedding_dimension(self) -> int:
        embeddings = self._dense_embeddings
        if isinstance(embeddings, EmbeddingServerEmbeddings):
            # Not paid, and its client keeps its own retry: it does not pass the gateway.
            sample = await asyncio.to_thread(embeddings.embed_query, "test")
            if not await embeddings._read_precision_once():
                # Never guess fp32: the fingerprint depends on what the setting asks for.
                raise EmbeddingModelUnavailableError("The embedding server did not say what weight precision it is set to")
            return len(sample)
        # Paid like any embedding request: one retry layer, and the size is kept per provider key.
        return await get_embedding_gateway().probe_dimension(embeddings)

    async def _init_collection(
        self, name: str | None = None, *, recreate: bool = False, create: bool = True,
        config_hash: str | None = None,
    ) -> bool:
        """False, with nothing done, when ``name`` is missing and ``create``
        is off. A collection dropped here is always created again.
        ``config_hash`` is the config the model was built from; a drop is
        refused when the stored config has moved on (``_ConfigMovedError``)."""
        name = name or self.collection_name
        info = await self.vector_db_service.get_collection_info(name)
        if info.exists:
            # Ensured on every start, not only at creation: a process that
            # died between the two left the collection without them. Before
            # the mismatch check, which filters on one: a collection recreated
            # from outside this store has none, and Redis cannot filter on a
            # field its index does not have.
            await self._ensure_payload_indexes(name)
        mismatch = await self._collection_mismatch(name, info)
        if mismatch:
            await self._recreate_mismatched(name, mismatch, leader=recreate, config_hash=config_hash)
        elif not info.exists:
            if not create:
                return False
            await self._create_collection(name)
        return True

    async def _recreate_mismatched(
        self, name: str, mismatch: str, *, leader: bool, config_hash: str | None,
    ) -> None:
        """Drop and re-create a collection that cannot serve the configured model.

        One that holds entities is dropped only on the rebuild leader's
        request (``leader``), which then refills it from the graph. One that
        holds none, such as a fresh install's, created with the default model
        before an admin configured one, any indexing replica drops: nothing
        is lost, and writes need not wait for the leader. "Holds" is what a
        filtered scroll sees, so on OpenSearch a point written since the last
        refresh does not count; such a point has the old dimension, which the
        new model cannot use, and the rebuild refills the new collection."""
        # A store that never drops (query, connectors) need not read it.
        holds_entities = not self.recreate_on_dimension_mismatch or await self._holds_entities(name)
        if not (leader or (self.recreate_on_dimension_mismatch and not holds_entities)):
            if self.recreate_on_dimension_mismatch and self._mismatch_report_due(name):
                self.logger.error(
                    "Entity collection '%s' does not match the embedding model (%s) and holds "
                    "entities, so only the entity index rebuild leader recreates and refills it; "
                    "entity writes fail until it has. Expected for a few seconds after a model "
                    "change; if it persists, look for entity_index_rebuild in the indexing log.",
                    name, mismatch,
                )
            raise VectorStoreError(
                f"Entity collection does not match the embedding model: {mismatch}. "
                "The indexing service recreates it.",
                details={"collection": name},
            )
        await self._under_recreate_lock(
            name,
            lambda: self._drop_and_create_under_lock(
                name, mismatch, leader=leader, holds_entities=holds_entities, config_hash=config_hash,
            ),
        )

    async def _under_recreate_lock(self, name: str, action: Callable[[], Awaitable[None]]) -> None:
        """Run ``action`` holding the lock that makes one replica at a time drop and create the collection."""
        redis = await redis_from_config_service(self.config_service)
        try:
            lock = RebuildJobLock(redis, key=_recreate_lock_key(name), ttl_seconds=_RECREATE_LOCK_SECONDS)
            if not await lock.try_acquire():
                raise VectorStoreError(
                    "Entity collection is being recreated by another replica; retrying later",
                    details={"collection": name},
                )
            try:
                await action()
            finally:
                try:
                    await lock.release()
                except Exception as exc:
                    self.logger.warning("Entity collection recreate lock not released (it expires): %s", error_text(exc))
        finally:
            with contextlib.suppress(Exception):
                await redis.aclose()

    async def reset_collection(self) -> bool:
        """Drop the collection and create it empty, with no pin; the entity index rebuild refills it from the graph.

        For the cleanup that drops every index holding embedding vectors: the entity index holds them too, so it
        goes with the records collections and its pin goes with it (the vectors first, the pin after, as for any
        drop). The new collection carries no stamp, so the rebuild reads it as a new collection and projects the
        graph into it again, as it does after a model change. False when this store has no one collection to reset.
        """
        name = self._shared_collection
        if name is None:
            return False
        # The rebuild is the one place the index may leave the width it has: the empty collection is
        # created at the configured Ollama width, which every other store then follows.
        await self._ensure_initialized(recreate=True, configured_width=True)
        # Kept here: a call running beside this one follows the old index until it is gone, and moves the client back.
        size = self._embedding_size

        async def drop_and_create() -> None:
            info = await self.vector_db_service.get_collection_info(name)
            if info.exists:
                await self._drop_collection(name)
            await CollectionPinStore(self.config_service, self.logger).release_collection(name)
            await self._create_collection(name, size)
            self._ready_collections.discard(name)

        await self._under_recreate_lock(name, drop_and_create)
        self.logger.info("Entity collection '%s' reset; the entity index rebuild refills it", name)
        return True

    def _mismatch_report_due(self, name: str) -> bool:
        now = time.monotonic()
        last = self._mismatch_reported_at.get(name)
        if last is not None and now - last < _INIT_RETRY_SECONDS:
            return False
        self._mismatch_reported_at[name] = now
        return True

    async def _drop_and_create_under_lock(
        self, name: str, mismatch: str, *, leader: bool, holds_entities: bool, config_hash: str | None,
    ) -> None:
        # The mismatch is judged against this process's model, read from its
        # config cache. A stale cache (a missed change notification) would
        # drop the collection another replica recreated for the new model.
        if await self._stored_config_hash() != config_hash:
            self._config_read_at = None
            raise _ConfigMovedError
        # Read again under the lock: another replica may have recreated it for
        # this model since the read that found the mismatch.
        current = await self.vector_db_service.get_collection_info(name)
        if current.exists and not await self._collection_mismatch(name, current):
            return
        if (
            current.exists and self._client_width is not None and not self._adopt_configured_width
            and current.dense_dimension not in (None, self._client_width)
        ):
            # A reset moved the index after this client was built to follow it: the client is the stale side.
            raise _ConfigMovedError
        if not leader and current.exists and await self._holds_entities(name):
            raise VectorStoreError(
                "Entity collection received entities while it was being recreated; "
                "the indexing service recreates it",
                details={"collection": name},
            )
        # The collection is a projection of the graph; the rebuild's marker
        # includes the model and the collection's stamp, so every pass re-runs
        # and refills it.
        self.logger.warning(
            "Recreating entity collection '%s': %s%s", name, mismatch,
            "" if holds_entities else " (it holds no entities)",
        )
        if current.exists:
            await self._drop_collection(name)
        await self._create_collection(name)

    async def _drop_collection(self, name: str) -> None:
        """Drop the collection's vectors between a new epoch and the confirmation of the drop (see ``CollectionEpochs``)."""
        epochs = CollectionPinStore(self.config_service, self.logger).epochs
        ticket = await epochs.begin_reset(name)
        self._drops += 1
        await self.vector_db_service.delete_collection(name)
        # Again once it is gone: an ensure that began during the deletion read the old schema, and the replacement must not join it.
        self._drops += 1
        await epochs.confirm_reset(ticket)

    async def _create_collection(self, name: str, size: int | None = None) -> None:
        size = size or self._embedding_size
        guard = self._guard()
        absent_at = CollectionPinStore(self.config_service, self.logger).now()
        config = replace(
            new_collection_config(size, enable_sparse=self._capabilities.supports_sparse_vectors),
            wal_capacity_mb=_WAL_CAPACITY_MB,
        )
        # The configured tier wins; without one, keyword indexes are memory-mapped, as the records collections' are.
        tier = config.tiers.payload_indexes
        self._pending_placement[name] = (self._drops, {"memory": tier.value} if tier is not None else {"on_disk": True})
        try:
            await self.vector_db_service.create_collection(collection_name=name, config=config)
        except Exception:
            # Another replica created it first: fine at this dimension. Its indexes are that replica's to place, so
            # this one's placement is dropped (re-sent with it after a failed read, one would move).
            self._pending_placement.pop(name, None)
            info = await self.vector_db_service.get_collection_info(name)
            if not (info.exists and info.dense_dimension == size):
                raise
        else:
            self.logger.info("Created entity vector collection '%s'", name)
        self._width_reads = {}
        # A pin left by a crash between the drop and the pin's removal; one claimed after the creation stays.
        await guard.replace_stale_for_writer(name, getattr(self._dense_embeddings, "model", None), absent_at)
        await self._ensure_payload_indexes(name)

    def _placement(self, name: str, drops: int) -> dict[str, Any] | None:
        pending = self._pending_placement.get(name)
        return pending[1] if pending is not None and pending[0] == drops else None

    async def _ensure_payload_indexes(self, name: str) -> None:
        """Create the payload indexes the collection lacks; one run per collection at a time.

        Only the missing ones: creating an index that is there is an update on Qdrant that takes the collection's
        segment locks, and this ran for all of them on every start. A provider that cannot read its schema gets every
        create, which is idempotent on every provider. Callers that arrive during a run wait for it; a drop made by
        this store starts a new key, so nobody joins the run of a collection that is gone. A new collection's indexes
        get its pending placement; an existing collection's keep theirs, since re-sending one with other params
        moves or rebuilds it."""
        key = (name, self._drops, asyncio.get_running_loop())  # a task is awaited only on its own loop
        ensures = self._index_ensures
        running = ensures.get(key)
        if running is None:
            # Collection-level work shared by every caller: no one request's context (org, unit of work) goes with it.
            running = spawn_detached(
                self._create_missing_payload_indexes(name), name="entity-index-ensure"
            )
            ensures[key] = running

            def forget(done: "asyncio.Future[None]") -> None:
                if ensures.get(key) is done:
                    del ensures[key]
                if not done.cancelled():
                    done.exception()

            running.add_done_callback(forget)
        await asyncio.shield(running)

    async def _create_missing_payload_indexes(self, name: str) -> None:
        """connectorIds and recordGroupIds are top-level payload siblings of metadata (not nested in it), see
        ``upsert_entities_batch``."""
        wanted = [
            ("metadata.orgId", {"type": "keyword"}),
            ("metadata.entityType", {"type": "keyword"}),
            ("metadata.entityId", {"type": "keyword"}),
            ("metadata.level", {"type": "keyword"}),
            ("metadata.kind", {"type": "keyword"}),
            # The guard counts points by this tag; Redis cannot filter a field its index does not have.
            (EMBED_PRECISION_FIELD, {"type": "keyword"}),
            (EMBED_EPOCH_FIELD, {"type": "keyword"}),
            *((f"metadata.{facet}", {"type": "keyword"}) for facet in ENTITY_FACET_FIELDS),
            (CONNECTOR_IDS_FIELD, {"type": "keyword"}),
            (RECORD_GROUP_IDS_FIELD, {"type": "keyword"}),
        ]
        present: frozenset[str] = frozenset()
        drops, complete = self._drops, True
        try:
            read = await self.vector_db_service.existing_payload_indexes(name, dict(wanted))
            present = frozenset(read) if isinstance(read, (set, frozenset)) else frozenset()
        except Exception as e:
            if store_unavailable(self.vector_db_service, e) is not None:
                # Out of reach: every create after it would wait out the same timeout. Raised so the caller does not record the setup as done.
                self.logger.warning("The entity indexes of %s could not be read, the store is unavailable: %s", name, error_text(e))
                raise
            if self._placement(name, drops) is None:
                # An existing collection: re-sending an index that is there without its placement moves it (Qdrant
                # applies an on_disk-only change), so nothing is sent; the next initialization tries again.
                self.logger.warning("Could not read the entity indexes of %s, leaving them for the next start: %s", name, error_text(e))
                return
            self.logger.warning("Could not read the entity indexes of %s, creating them all: %s", name, error_text(e))
        for field, schema in wanted:
            if field in present:
                continue
            if self._drops != drops:
                # The collection this run read was dropped and replaced meanwhile: its creator ensures the new one.
                return
            # Read per create: a creator that records the placement after this run started still places the rest.
            placement = self._placement(name, drops)
            try:
                await self.vector_db_service.create_index(
                    collection_name=name,
                    field_name=field,
                    field_schema={**schema, **placement} if placement else schema,
                )
            except Exception as e:
                complete = False
                # Redis reports a refused index instead of hiding it; the entity
                # index keeps working without it, as it did before.
                self.logger.warning("Failed to create entity index %s on %s: %s", field, name, error_text(e))
                if store_unavailable(self.vector_db_service, e) is not None:
                    # Raised, not returned: an ensure that stopped early is not a success, so initialization fails and retries.
                    raise
        if complete and self._pending_placement.get(name, (None,))[0] == drops:
            self._pending_placement.pop(name, None)

    async def _collection_mismatch(self, name: str, info: VectorCollectionInfo) -> str | None:
        """Why the existing collection cannot serve this model, or None.

        At the same dimension another model's vectors would answer this
        model's queries with no error, so the model one point records counts
        as well as the dimension."""
        if not info.exists:
            return None
        if getattr(self._capabilities, "spaces_per_org", False) is True:
            # The model belongs to each org's space, which a call can only see
            # for its own org; the provider refuses a write of another model.
            # Nothing here may read or drop the collection of every org.
            return None
        if info.dense_dimension and info.dense_dimension != self._embedding_size:
            return f"dimension {info.dense_dimension}, model now produces {self._embedding_size}"
        stored = await self._model_of_a_stored_point(name)
        if stored is not None and not same_embedding_model(stored, self._fingerprint()):
            return f"its points were embedded by {stored}, the model is now {self._fingerprint()}"
        return None

    async def _model_of_a_stored_point(self, collection: str | None = None) -> str | None:
        """The model recorded on one point of the collection; None when it has
        no point or the point predates the field. Raises when the read fails:
        the caller cannot tell whether the collection still holds another
        model's vectors.

        One point is enough: the rebuild leader recreates the collection
        whenever the model changes, and writes embedded with a model the
        stored config no longer names are refused (``_raise_if_config_moved``),
        so apart from points that predate the field a collection holds one
        model's points. Points that predate the field are paged past until
        one records a model or the scroll ends. Where the provider cannot page
        further (``ScrollWindowExceededError``, Redis's result window) the
        model is unknown, as when no point records one: initialisation must
        not fail on a collection it accepted before. Any other failed read
        raises."""
        collection = collection or self.collection_name
        page = await self._entity_page(collection, _MODEL_PROBE_PAGE)
        seen = 0
        while True:
            for point in page.points:
                stored = _entity_metadata(point.payload).get(EMBEDDING_MODEL_FIELD)
                if stored:
                    return stored
            seen += len(page.points)
            if not page.points or not page.next_offset:
                return None
            try:
                page = await self._entity_page(collection, _MODEL_PROBE_PAGE, page.next_offset)
            except ScrollWindowExceededError as exc:
                self.logger.warning(
                    "Read %d entity points of '%s' without finding a recorded embedding model "
                    "and cannot read further (%s); treating the collection as written by the "
                    "current one", seen, collection, error_text(exc),
                )
                return None

    async def _holds_entities(self, collection: str) -> bool:
        """Whether the collection holds an entity point (the stamp point is
        not one). Raises when the read fails."""
        return bool((await self._entity_page(collection, 1)).points)

    async def _entity_page(self, collection: str, limit: int, offset: str | None = None) -> ScrollResult:
        from app.models.entities import EntityType

        return await self.vector_db_service.scroll(
            collection_name=collection,
            scroll_filter=await self.vector_db_service.filter_collection(
                must={"metadata.entityType": [t.value for t in EntityType]},
            ),
            limit=limit,
            offset=offset,
            with_payload=[f"metadata.{EMBEDDING_MODEL_FIELD}"],
        )

    async def embedding_config_version(self) -> str | None:
        """``embedding_client_key`` of the configured models, None when the
        config cannot be read. A cache read; initialises nothing."""
        read = await self._read_embedding_config()
        return read[0] if read else None

    async def embedding_fingerprint(self, *, recreate: bool = False) -> str:
        """``provider:model:dimension`` of the model writing this collection.

        Initialises the store (``recreate``: see ``_ensure_initialized``).
        Stored vectors must be rewritten when it names another model, not when
        only the provider serving it changed (``same_embedding_model``)."""
        await self._ensure_initialized(recreate=recreate)
        return self._fingerprint()

    def _fingerprint(self) -> str:
        """``provider:model:dimension``, plus ``@int8-w`` when the setting asks for int8.

        The setting's intent, not what happens to serve: a boot that falls back to fp32 must not change it and
        make the whole entity index be rebuilt twice. fp32 adds nothing, so existing fingerprints are unchanged.
        A provider with one space per org names the space by this text, so it keeps its identity unchanged.
        """
        base = f"{self._model_id}:{self._embedding_size}"
        embedder = self._dense_embeddings
        if (
            isinstance(embedder, EmbeddingServerEmbeddings)
            and embedder.intent == "int8-w"
            and getattr(self._capabilities, "spaces_per_org", False) is not True
        ):
            return f"{base}@int8-w"
        return base

    # ------------------------------------------------------------------
    # Deterministic point ID
    # ------------------------------------------------------------------

    @staticmethod
    def _point_id(org_id: str, entity_type: str, entity_id: str) -> str:
        """Derive a stable UUID5 so the same entity always maps to the same point."""
        namespace = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")
        return str(uuid.uuid5(namespace, f"{org_id}:{entity_type}:{entity_id}"))

    @staticmethod
    def _entity_key(org_id: str, entity_type: str, entity_id: str) -> str:
        return f"{org_id}:{entity_type}:{entity_id}"

    # ------------------------------------------------------------------
    # Embedding helpers
    # ------------------------------------------------------------------

    # asyncio.to_thread rather than run_in_executor: it carries contextvars
    # (tracing) into the worker thread.
    async def _embed(self, texts: list[str]) -> list[list[float]]:
        embeddings = self._dense_embeddings
        if isinstance(embeddings, EmbeddingServerEmbeddings):
            return await asyncio.to_thread(embeddings.embed_documents, texts)
        return await get_embedding_gateway().call(lambda: asyncio.to_thread(embeddings.embed_documents, texts))

    async def _embed_witnessed(self, texts: list[str]) -> tuple[list[list[float]], tuple[str, bool] | None]:
        """Vectors for entities and the precision the bundled server says made them (None for any other provider)."""
        if isinstance(self._dense_embeddings, EmbeddingServerEmbeddings):
            vectors, precision, fallback = await asyncio.to_thread(self._dense_embeddings.embed_documents_witnessed, texts)
            return vectors, (precision, fallback)
        return await self._embed(texts), None

    def _guard(self) -> PrecisionGuard:
        guard = getattr(self, "_precision_guard", None)
        if guard is None:
            guard = PrecisionGuard(CollectionPinStore(self.config_service, self.logger), self.vector_db_service, self.logger)
            self._precision_guard = guard
        return guard

    async def _drain_debt(self, collection: str, org_id: str) -> None:
        """Settle what an earlier unconfirmed batch of this organisation left owing; never delays or fails a write."""
        try:
            await self._guard().drain_debt(collection, org_id, throttle=True)
        except Exception:
            self.logger.warning("could not settle the debt of unconfirmed entity batches of '%s'", collection, exc_info=True)

    async def _embed_sparse(self, texts: list[str]) -> list[Any]:
        if not self._sparse_embedder:
            return [None] * len(texts)
        # File names join their words with underscores, which the embedder takes for letters: "Protocol_Harbor_77" would be one word.
        # That word stays beside its parts: it is all that a point stored before has, and an unchanged point is not written again.
        return await self._sparse_embedder.embed_documents([
            " ".join([text.replace("_", " "), *(word for word in re.findall(r"\w+", text) if "_" in word)]) for text in texts
        ])

    # ------------------------------------------------------------------
    # Public API — upsert
    # ------------------------------------------------------------------

    async def upsert_entity(self, entity: EntityRecord) -> None:
        """Embed and upsert a single entity into the entities collection."""
        await self.upsert_entities_batch([entity])

    async def upsert_entities_batch(
        self,
        entities: list[EntityRecord],
        batch_size: int = 64,
        *,
        merge_membership: bool = True,
    ) -> EntityWriteOutcome:
        """Batch-embed and upsert a list of EntityRecord objects.

        Returns what happened to each entity (``EntityWriteOutcome``), counts
        it in ``pipeshub_entity_index_writes_total``, and logs the ids of the
        entities that were not written. A failed batch never raises.

        ``connectorIds``/``recordGroupIds`` are merged with whatever is
        already stored for that entity, not replaced. A point whose stored
        text, metadata, membership and embedding model already match is not
        written; one whose only change is membership has its arrays rewritten
        by id without re-embedding; a point embedded by another model is
        re-embedded.

        Embedding happens before the entities' locks are taken (see
        ``_entity_lock``), so records sharing a popular entity do not wait on
        each other's embedding call. A point the unlocked first read finds
        already current is counted unchanged there, without its lock, unless
        a delete or the rollback of an unconfirmed write may remove it unseen
        (see ``_delete_locks``). Every other
        point is read again under the locks and its membership merged against
        that read, so two concurrent batches cannot drop each other's update;
        a point whose content changed between the two reads is embedded there.

        ``merge_membership=False`` writes ``entity.connector_ids``/
        ``record_group_ids`` as-is instead of unioning with what is already
        stored, for record and record-group points, whose membership is
        exactly their own connector and group. A failed state read then
        rewrites the batch in full rather than skipping it.
        """
        await self._ensure_initialized()
        outcome = EntityWriteOutcome()
        if not entities:
            return outcome
        failed_keys: list[str] = []
        # A batch may span orgs, and so collections. One org per write: a
        # provider with a space per org takes one org at a time.
        by_collection: dict[tuple[str, str], list[EntityRecord]] = {}
        for entity in self._coalesce_by_key(entities):
            try:
                by_collection.setdefault((self._collection_name_for(entity.org_id), entity.org_id), []).append(entity)
            except Exception as exc:
                self.logger.error(
                    "No entity collection for org '%s'; %s/%s not written: %s",
                    entity.org_id, entity.entity_type.value, entity.entity_id, error_text(exc),
                )
                outcome.failed += 1
                failed_keys.append(f"{entity.entity_type.value}/{entity.entity_id}")
        batches = [
            (collection, start, group[start : start + batch_size])
            for (collection, _org), group in by_collection.items()
            for start in range(0, len(group), batch_size)
        ]
        drained: set[str] = set()
        for collection, start, batch in batches:
            if collection not in drained and batch:
                drained.add(collection)
                await self._drain_debt(collection, batch[0].org_id)
            named = [e for e in batch if e.name.strip()]
            outcome.skipped += len(batch) - len(named)
            for entity in batch:
                if not entity.name.strip():
                    self.logger.warning(
                        "Skipping entity with empty name: %s / %s", entity.entity_type, entity.entity_id,
                    )
            if not named:
                continue
            # Each entity is counted when its write lands; whatever a failure
            # leaves unaccounted is counted failed, so none is counted twice.
            settled: set[str] = set()
            try:
                await self._upsert_batch(collection, named, outcome, settled, merge_membership=merge_membership)
            except _MembershipReadError as exc:
                self.logger.warning("Skipping entity upsert batch, membership unknown: %s", error_text(exc))
            except PrecisionFlip:
                # Not a failed batch: the index holds the other precision, and the caller waits for that to end.
                self._ready_collections.discard(collection)
                raise
            except PrecisionUnreadable:
                # Not a failed write to count and move on from: nobody knows what the index holds, so the caller retries.
                self._ready_collections.discard(collection)
                raise
            except Exception as exc:
                # The embedding call's error carries the provider's body, which can echo the entity names.
                log_failure(
                    self.logger, "entity_index.upsert_failed", exc, include_error_text=False,
                    batch_start=start, count=len(named),
                )
            unwritten = [e for e in named if self._key_of(e) not in settled]
            if unwritten:
                # Checked again on the next write: it may have been dropped
                # (org deleted) or recreated for another model.
                self._ready_collections.discard(collection)
            outcome.failed += len(unwritten)
            failed_keys.extend(f"{e.entity_type.value}/{e.entity_id}" for e in unwritten)
        self._report(outcome, failed_keys)
        return outcome

    @staticmethod
    def _stored_id(point_id: str, fence: Fence | None) -> str:
        """The id a point is stored under. ``states``, ``vectors``, ``witnessed`` and ``settled`` keep the logical id."""
        return fence.point_id(point_id) if fence is not None else point_id

    def _key_of(self, entity: EntityRecord) -> str:
        return self._point_id(entity.org_id, entity.entity_type.value, entity.entity_id)

    async def _upsert_batch(
        self,
        collection: str,
        named: list[EntityRecord],
        outcome: EntityWriteOutcome,
        settled: set[str],
        *,
        merge_membership: bool,
    ) -> None:
        """Write one batch, counting each entity in ``outcome`` and adding its
        point id to ``settled`` only once its write has landed (or none was
        needed). Raises on failure; the caller counts the rest as failed."""
        await self._ensure_initialized()
        await self._ensure_collection(collection)
        generation = self._generation
        config_hash = self._config_hash
        fingerprint = self._fingerprint()
        # The epoch this batch is accepted under: read before anything is embedded, checked when the pin is claimed
        # and again once the points are written, and written into every point.
        fence = await self._guard().capture(collection)
        # An entity stored with the other precision than the pin's is not unchanged: it is written again.
        pinned = (await self._guard().standing(collection, named[0].org_id, fresh=True, derive=False)).precision
        # Read and embed without the locks. A failed read in merge mode skips
        # the batch: merging against an assumed-empty state would drop every
        # other writer's membership.
        turn = self._delete_turns
        try:
            early = await self._fetch_existing_states(collection, named, fence)
        except _MembershipReadError as exc:
            if merge_membership:
                raise
            self.logger.warning("Entity state read failed; rewriting %d points in full: %s", len(named), error_text(exc))
            early = {}
        # A point the unlocked read finds already current is settled here, not under its lock. The record-group point is in
        # every file's batch, so with the lock the files of one repo queued on it through each other's whole write.
        # Not while a delete or an unconfirmed write's rollback may remove the point unseen: see ``_delete_locks``.
        undisturbed = turn == self._delete_turns
        current = {self._key_of(e) for e in named if undisturbed
                   and not self._deleting[self._entity_key(e.org_id, e.entity_type.value, e.entity_id)]
                   and self._already_current(
                       early.get(self._key_of(e)), e, fingerprint, pinned, merge_membership=merge_membership)}
        outcome.unchanged += len(current)
        settled.update(current)
        named = [e for e in named if self._key_of(e) not in current]
        if not named:
            return
        vectors = await self._embed_changed(named, early, fingerprint, pinned)

        async with contextlib.AsyncExitStack() as locks:
            # Sorted, deduped acquisition order rules out circular waits
            # between overlapping concurrent batches.
            for key in sorted({self._entity_key(e.org_id, e.entity_type.value, e.entity_id) for e in named}):
                await locks.enter_async_context(self._entity_lock(key))
            try:
                states = await self._fetch_existing_states(collection, named, fence)
            except _MembershipReadError as exc:
                if merge_membership:
                    raise
                self.logger.warning("Entity state re-read failed; rewriting %d points in full: %s", len(named), error_text(exc))
                states = {}

            # The pin read before the embed only chose what to embed. A reset can move it while this batch waited for
            # the locks, and a stored point is judged against the pin as it is now, with the states just read. A batch
            # that finds nothing stored has nothing to judge and costs no read.
            if any(state.get("exists") for state in states.values()):
                pinned = (await self._guard().standing(collection, named[0].org_id, fresh=True, derive=False)).precision
            pending: list[tuple[EntityRecord, list[str], list[str]]] = []
            for entity in named:
                point_id = self._point_id(entity.org_id, entity.entity_type.value, entity.entity_id)
                existing = states.get(point_id)
                if merge_membership and existing is not None:
                    connector_ids = self._union_ids(existing["connectorIds"], entity.connector_ids)
                    record_group_ids = self._union_ids(existing["recordGroupIds"], entity.record_group_ids)
                else:
                    connector_ids = self._union_ids([], entity.connector_ids)
                    record_group_ids = self._union_ids([], entity.record_group_ids)
                facets = self._facets_to_add(existing, entity, fingerprint, pinned) if existing is not None else None
                if facets is not None:
                    membership_moved = (
                        list(existing["connectorIds"]) != connector_ids
                        or list(existing["recordGroupIds"]) != record_group_ids
                    )
                    if not self._already_current(
                        existing, entity, fingerprint, pinned, merge_membership=merge_membership,
                    ):
                        self._raise_if_model_changed(generation)
                        # The stored vector is still right; only the arrays
                        # or facets move. Written by id: a search-based update
                        # cannot see a point the index has not refreshed yet.
                        await self.vector_db_service.update_payload_by_ids(
                            collection, [self._stored_id(point_id, fence)],
                            {
                                **({CONNECTOR_IDS_FIELD: connector_ids, RECORD_GROUP_IDS_FIELD: record_group_ids}
                                   if membership_moved else {}),
                                **{f"metadata.{facet}": value for facet, value in facets.items()},
                            },
                            org_id=entity.org_id,
                        )
                        outcome.membership_only += 1
                    else:
                        outcome.unchanged += 1
                    settled.add(point_id)
                    continue
                pending.append((entity, connector_ids, record_group_ids))

            if not pending:
                return
            # Content changed between the reads: embed it here, under the lock.
            late = [entity for entity, _, _ in pending
                    if self._point_id(entity.org_id, entity.entity_type.value, entity.entity_id) not in vectors]
            if late:
                vectors |= await self._embed_entities(late)
            self._raise_if_model_changed(generation)

            # The weights that made each vector, as the server said; checked against the index before the write.
            witnessed = {
                self._point_id(e.org_id, e.entity_type.value, e.entity_id): vectors[
                    self._point_id(e.org_id, e.entity_type.value, e.entity_id)
                ][2]
                for e, _, _ in pending
            }
            # One org per batch (see upsert_entities_batch). An index with no pin is derived from its points before
            # an int8 claim, so points written before the pins existed (fp32) are found and not mixed with.
            batch_org = named[0].org_id
            for precision, fallback in {w for w in witnessed.values() if w is not None}:
                await self._guard().verify_batch(
                    collection, batch_org, precision, fallback=fallback, intent="int8-w", fence=fence,
                )

            points = []
            for entity, connector_ids, record_group_ids in pending:
                point_id = self._point_id(entity.org_id, entity.entity_type.value, entity.entity_id)
                dense, sparse, _ = vectors[point_id]
                tag = {POINT_PRECISION: witnessed[point_id][0], POINT_EPOCH: fence.token} if witnessed.get(point_id) else {}
                points.append(VectorPoint(
                    id=self._stored_id(point_id, fence),
                    dense_vector=dense,
                    sparse_vector=sparse,
                    payload={
                        "page_content": entity.embedding_text,
                        "metadata": {**entity.to_vector_payload(), EMBEDDING_MODEL_FIELD: fingerprint, **tag},
                        CONNECTOR_IDS_FIELD: connector_ids,
                        RECORD_GROUP_IDS_FIELD: record_group_ids,
                    },
                ))
            await self._raise_if_config_moved(config_hash)
            # Visible before its precision is confirmed: another batch must not settle it unlocked, as a failed
            # confirmation deletes it (``_upsert_batch``'s skip waits on the lock instead and reads after the rollback).
            rollback_keys = sorted({self._entity_key(e.org_id, e.entity_type.value, e.entity_id)
                                    for e, _, _ in pending if witnessed.get(self._key_of(e))})
            with self._may_remove(rollback_keys):
                try:
                    await self.vector_db_service.upsert_points(collection_name=collection, points=points)
                except VectorWriteNotCompleted:
                    # The store may still apply the write after the pin moves: it is as unconfirmed as a cancelled one.
                    await self._note_unsettled(collection, batch_org, witnessed, [e for e, _, _ in pending], fence)
                    raise
                await self._confirm_precision_after_write(
                    collection, batch_org, witnessed, [e for e, _, _ in pending], fence,
                )
            outcome.written += len(points)
            settled.update(
                self._point_id(e.org_id, e.entity_type.value, e.entity_id) for e, _, _ in pending
            )

    async def _confirm_precision_after_write(
        self, collection: str, org: str, witnessed: dict[str, tuple[str, bool] | None], written: list[EntityRecord],
        fence: Fence,
    ) -> None:
        """The pin is read again after the write: a cleanup that released it, or a writer of the other precision that
        claimed it, between the check and the write would otherwise leave these points beside the other precision.

        On a definite verdict (the pin holds another precision, or the epoch moved) the entity points this batch wrote at that
        precision and epoch are removed and the error is raised (a flip is handed back to the queue). Any other outcome (a pin that
        cannot be read or is missing, a cancellation) removes nothing and leaves a debt entry settled later by reading the pin and the
        epoch again: an entity point is shared, so it is never removed on a guess. The error is raised either way.
        """
        guard = self._guard()
        precisions = self._batch_precisions(witnessed)
        for i, precision in enumerate(precisions):
            extras = self._written_extras(org, precision, witnessed, written)
            try:
                await guard.confirm_after_write(collection, org, precision, fence)
            except UNCONFIRMED_WRITE as exc:
                if not extras:
                    raise
                settled = await guard.settle_unconfirmed(collection, org, precision, fence, extras, exc)
                if settled is None:
                    continue
                if settled is exc:
                    raise
                raise settled from exc
            except asyncio.CancelledError:
                # This precision and the ones not confirmed yet: their points are written, so all of them are unconfirmed.
                await self._note_unsettled(collection, org, witnessed, written, fence, precisions[i:], cancelled=True)
                raise

    async def _note_unsettled(
        self, collection: str, org: str, witnessed: dict[str, tuple[str, bool] | None], written: list[EntityRecord],
        fence: Fence, precisions: list[str] | None = None, *, cancelled: bool = False,
    ) -> None:
        """Leave a debt entry for every precision (or those of *precisions*) of a batch whose write may still land unconfirmed.
        Raises only a cancellation that arrives while they are written (see ``PrecisionGuard.note_debts``)."""
        if precisions is None:
            precisions = self._batch_precisions(witnessed)
        entries = [(p, extra) for p in precisions for extra in self._written_extras(org, p, witnessed, written)]
        await self._guard().note_debts(collection, org, entries, fence, cancelled=cancelled)

    @staticmethod
    def _batch_precisions(witnessed: dict[str, tuple[str, bool] | None]) -> list[str]:
        return sorted({w[0] for w in witnessed.values() if w is not None})

    def _written_extras(
        self, org: str, precision: str, witnessed: dict[str, tuple[str, bool] | None], written: list[EntityRecord],
    ) -> list[dict]:
        """The filter terms that name the entity points this batch wrote at *precision*, one per entity type."""
        by_type: dict[str, list[str]] = {}
        for entity in written:
            point = witnessed.get(self._point_id(entity.org_id, entity.entity_type.value, entity.entity_id))
            if point is not None and point[0] == precision:
                by_type.setdefault(entity.entity_type.value, []).append(entity.entity_id)
        if not by_type:
            self.logger.error("The %s entity points of an unconfirmed batch (org %s) were not removed: the batch names no entity", precision, org)
        return [
            {"metadata.entityType": [entity_type], "metadata.entityId": sorted(ids)} for entity_type, ids in sorted(by_type.items())
        ]

    async def _embed_changed(
        self, entities: list[EntityRecord], states: dict[str, dict[str, Any]], fingerprint: str,
        precision: str | None = None,
    ) -> dict[str, tuple[list[float], Any, tuple[str, bool] | None]]:
        """Vectors, by point id, for the entities whose stored content does
        not already match (per ``states``)."""
        changed = [
            e for e in entities
            if self._facets_to_add(
                states.get(self._point_id(e.org_id, e.entity_type.value, e.entity_id)) or {}, e, fingerprint, precision,
            ) is None
        ]
        return await self._embed_entities(changed) if changed else {}

    async def _embed_entities(
        self, entities: list[EntityRecord],
    ) -> dict[str, tuple[list[float], Any, tuple[str, bool] | None]]:
        """Vectors by point id, each with the precision the server said made it (None for a provider that does not say).

        The witness travels with its vector: this runs before the entity locks, so concurrent batches of the same
        entity must not hand their witnesses to each other through the store.
        """
        texts = [e.embedding_text for e in entities]
        dense, witnessed = await self._embed_witnessed(texts)
        sparse = await self._embed_sparse(texts)
        return {
            self._point_id(e.org_id, e.entity_type.value, e.entity_id): (d, sp, witnessed)
            for e, d, sp in zip(entities, dense, sparse)
        }

    def _raise_if_model_changed(self, generation: int) -> None:
        """Refuse a write whose vectors, or whose judgement that the stored
        vector is current, came from a model since replaced. The rebuild
        re-runs under the new model's marker and writes the entity again."""
        if self._generation != generation:
            raise VectorStoreError(
                "Embedding model changed during the entity write",
                details={"collection": self.collection_name},
            )

    async def _raise_if_config_moved(self, config_hash: str | None) -> None:
        """Refuse a write embedded with a model the stored config no longer
        names. The generation check only sees this process's own switch;
        another replica may already have recreated the collection for the new
        model while this one still holds the old config in its cache (a missed
        or late notification). Read from the store, not the cache, once per
        written batch, as the records path does per record.

        Unlike initialisation, an unreadable config refuses the write: this
        process cannot tell whether the collection now belongs to another
        model. The batch is counted failed and the rebuild writes it again."""
        try:
            stored = await self._stored_config_hash()
        except Exception as exc:
            raise VectorStoreError(
                "Cannot confirm the embedding model before an entity write",
                details={"collection": self.collection_name, "error": str(exc)},
            ) from exc
        if stored != config_hash:
            raise VectorStoreError(
                "Embedding model config changed since this entity write was embedded",
                details={"collection": self.collection_name},
            )

    async def _stored_config_hash(self) -> str:
        """``embedding_client_key`` of the config in the key-value store, not
        this process's cache. Raises when it cannot be read."""
        return embedding_client_key(await self._load_embedding_configs(use_cache=False))

    def _report(self, outcome: EntityWriteOutcome, failed_keys: list[str]) -> None:
        for name in ("written", "membership_only", "unchanged", "skipped", "failed"):
            platform_events.emit("entity_index.entities.written", operation="upsert", outcome=name, count=getattr(outcome, name))
        if failed_keys:
            shown = ", ".join(failed_keys[:_LOGGED_FAILED_IDS])
            more = len(failed_keys) - _LOGGED_FAILED_IDS
            self.logger.warning(
                "Entity points not written (%d): %s%s",
                len(failed_keys), shown, f" and {more} more" if more > 0 else "",
            )

    @staticmethod
    def _coalesce_by_key(entities: list["EntityRecord"]) -> list["EntityRecord"]:
        """Collapse repeats of one entity, unioning their membership.

        Two extracted names in a record can resolve to the same canonical node,
        so one batch can carry that entity twice. Both would build the same
        deterministic point id, and the later one would overwrite the earlier
        one's membership instead of adding to it.
        """
        merged: dict[tuple[str, str, str], EntityRecord] = {}
        for entity in entities:
            key = (entity.org_id, entity.entity_type.value, entity.entity_id)
            first = merged.get(key)
            if first is None:
                merged[key] = entity
                continue
            merged[key] = first.model_copy(update={
                "connector_ids": EntityVectorStore._union_ids(
                    first.connector_ids, entity.connector_ids
                ),
                "record_group_ids": EntityVectorStore._union_ids(
                    first.record_group_ids, entity.record_group_ids
                ),
                "aliases": EntityVectorStore._union_ids(
                    first.aliases, entity.aliases
                ),
            })
        return list(merged.values())

    def _entity_lock(self, key: str) -> asyncio.Lock:
        """Get-or-create the lock for an entity key on the running event loop.

        No guard lock is needed: there is no ``await`` between the lookup and
        the insert, so this is atomic on a single-threaded event loop. Keyed
        by ``(loop, entity)`` for the same reason as ``membership.py``'s
        ``_vrid_lock`` — indexing runs some work on a worker-thread loop and
        some on the main loop, and a single shared lock per key would turn a
        cross-loop call into a hard error.
        """
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        lock_map_key = (loop_id, key)
        lock = self._entity_locks.get(lock_map_key)
        if lock is None:
            lock = asyncio.Lock()
            self._entity_locks[lock_map_key] = lock
        return lock

    @contextlib.asynccontextmanager
    async def _delete_locks(self, keys: list[str]) -> AsyncIterator[None]:
        """Hold the entities' locks (``keys`` sorted) for a delete that judges them by a read made under the locks.

        Such a delete relies on an upsert that its read missed waiting on the lock and rewriting the point after it.
        ``_upsert_batch`` settles a point its unlocked read finds current without the lock, so it does that only when
        no delete of the entity was held or awaited at the read's end and no delete of any entity started or ended
        during the read (one turn counter for the store). The same holds for a write awaiting its precision
        confirmation, whose rollback deletes its points (``_may_remove``). A
        delete starting later reads after the upsert began, so it sees the record that the upsert writes for.

        A delete *starting* during the read matters because of the connector-cleanup strip of a shared point
        (``_strip_or_delete``): it never asks the graph, so it can strip the point after the read took it even though the
        upsert's record exists. Keep the turn counter; a snapshot of ``_deleting`` at the read's start would miss it.
        """
        with self._may_remove(keys):
            async with contextlib.AsyncExitStack() as locks:
                for key in keys:
                    await locks.enter_async_context(self._entity_lock(key))
                yield

    @contextlib.contextmanager
    def _may_remove(self, keys: list[str]) -> Iterator[None]:
        """Mark the entities' points as ones that may be removed unseen until the block ends: a delete's, or a write's
        whose precision a rollback may still remove (``_confirm_precision_after_write``). See ``_delete_locks``."""
        self._delete_turns += 1
        self._deleting.update(keys)
        try:
            yield
        finally:
            self._deleting.subtract(keys)
            for key in keys:
                if self._deleting[key] <= 0:
                    del self._deleting[key]
            self._delete_turns += 1

    async def _retrieve(self, collection: str, org_id: str, ids: list[str]) -> list[VectorPoint]:
        """A read by id, which names no org itself: it takes the one bound for the
        call (a job such as the rebuild has none; a bound other org is refused)."""
        with org_context.for_org(org_id, job="entity_store"):
            return await self.vector_db_service.retrieve_points(collection, ids)

    async def _fetch_existing_states(
        self, collection: str, entities: list[EntityRecord], fence: Fence | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Each entity's stored membership and text, keyed by its logical point id (the one ``_point_id`` gives).

        The point is read under the id it is stored with: the logical one made specific to the epoch of *fence*.

        Read by id, not by search: a search does not see writes an OpenSearch
        index has not refreshed yet, so a merge against it would drop an
        update made seconds earlier. ``exists`` is False for an entity's
        first-ever write. A lookup *failure* raises ``_MembershipReadError``:
        the point ID is deterministic, so upserting against an assumed-empty
        state would replace the stored membership with only what this caller
        knows about. A read that a write follows must be made under the
        entities' locks (``_entity_lock``), held until the write; the unlocked
        first read of ``_upsert_batch`` only chooses what to embed and which
        points are already current.
        """
        ids = [
            self._point_id(e.org_id, e.entity_type.value, e.entity_id) for e in entities
        ]
        stored_ids = {point_id: self._stored_id(point_id, fence) for point_id in ids}
        try:
            points = await self._retrieve(collection, entities[0].org_id, list(stored_ids.values()))
        except Exception as exc:
            raise _MembershipReadError(
                f"membership read failed for {len(ids)} entities"
            ) from exc
        by_id = {point.id: point.payload or {} for point in points}
        states: dict[str, dict[str, Any]] = {}
        for point_id in ids:
            payload = by_id.get(stored_ids[point_id])
            if payload is None:
                states[point_id] = {
                    "exists": False,
                    "connectorIds": [],
                    "recordGroupIds": [],
                    "page_content": None,
                    "metadata": None,
                }
                continue
            states[point_id] = {
                "exists": True,
                "connectorIds": list(payload.get(CONNECTOR_IDS_FIELD) or []),
                "recordGroupIds": list(payload.get(RECORD_GROUP_IDS_FIELD) or []),
                "page_content": payload.get("page_content"),
                "metadata": _entity_metadata(payload),
            }
        return states

    @staticmethod
    def _same_content(
        existing: dict[str, Any], entity: EntityRecord, fingerprint: str, precision: str | None = None,
    ) -> bool:
        """True when the stored text and metadata are what ``entity`` would
        write and the stored vector came from the current model, so it needs
        no re-embedding.

        With *precision* (the index's pin), a point tagged with the other precision is not the same: it is written
        again, over the same id, so a point left by a writer that died before it confirmed is replaced, not kept."""
        if not existing.get("exists") or existing.get("page_content") != entity.embedding_text:
            return False
        metadata = dict(existing.get("metadata") or {})
        stored = metadata.pop(POINT_PRECISION, None)  # which weights made the vector is not content: the fingerprint carries the setting
        if precision and stored in (FP32, INT8) and stored != precision:
            return False
        metadata.pop(POINT_EPOCH, None)
        return (
            same_embedding_model(metadata.pop(EMBEDDING_MODEL_FIELD, None), fingerprint)
            and metadata == entity.to_vector_payload()
        )

    @classmethod
    def _facets_to_add(
        cls, existing: dict[str, Any], entity: EntityRecord, fingerprint: str, precision: str | None = None,
    ) -> dict[str, str] | None:
        """The facet fields to write when the stored point differs from
        ``entity`` in nothing but facets it lacks or holds another value of
        (none when it differs in nothing); None when it must be rewritten. A
        point written before facets existed thus gets them without being
        re-embedded."""
        if cls._same_content(existing, entity, fingerprint, precision):
            return {}
        if not existing.get("exists") or existing.get("page_content") != entity.embedding_text:
            return None
        stored = dict(existing.get("metadata") or {})
        stored_precision = stored.pop(POINT_PRECISION, None)
        if precision and stored_precision in (FP32, INT8) and stored_precision != precision:
            return None
        stored.pop(POINT_EPOCH, None)
        if stored.pop(EMBEDDING_MODEL_FIELD, None) != fingerprint:
            return None
        wanted = entity.to_vector_payload()
        stored_facets = {f: stored.pop(f) for f in ENTITY_FACET_FIELDS if f in stored}
        wanted_facets = {f: wanted.pop(f) for f in ENTITY_FACET_FIELDS if f in wanted}
        # A facet the entity no longer has cannot be removed by a merge.
        if stored != wanted or not set(stored_facets) <= set(wanted_facets):
            return None
        return {f: v for f, v in wanted_facets.items() if stored_facets.get(f) != v}

    @classmethod
    def _already_current(
        cls, existing: dict[str, Any] | None, entity: EntityRecord, fingerprint: str, precision: str | None,
        *, merge_membership: bool,
    ) -> bool:
        """True when the stored point is what the write would leave: same content, model and precision, and the
        membership it would write (the union with what is stored when merging, the entity's own otherwise)."""
        if not existing or cls._facets_to_add(existing, entity, fingerprint, precision) != {}:
            return False
        base = existing if merge_membership else {"connectorIds": [], "recordGroupIds": []}
        return (list(existing["connectorIds"]) == cls._union_ids(base["connectorIds"], entity.connector_ids)
                and list(existing["recordGroupIds"]) == cls._union_ids(base["recordGroupIds"], entity.record_group_ids))

    @staticmethod
    def _union_ids(existing: list[str], new: list[str]) -> list[str]:
        """Dedup, order-preserving union."""
        seen: set[str] = set()
        merged: list[str] = []
        for value in (*existing, *new):
            if value and value not in seen:
                seen.add(value)
                merged.append(value)
        return merged

    async def update_entity_facets(
        self, org_id: str, entity_type: str, facets_by_id: dict[str, dict[str, str]],
    ) -> int:
        """Write facet fields onto existing points of ``entity_type``, by entity
        id, leaving their text, vector and membership alone; ids with no point
        are skipped. One write per distinct set of facets. Returns the writes
        made (0 when the org has no collection). Raises on a vector DB failure."""
        wanted = {entity_id: facets for entity_id, facets in facets_by_id.items() if entity_id and facets}
        if not org_id or not wanted:
            return 0
        collection = await self.existing_collection(org_id)
        if collection is None:
            return 0
        # Under the ids the points are stored under: a collection reset before facets existed holds its points under
        # ids made for the reset's token (``Fence.point_id``), and a write by logical id would miss every one of them
        # without an error. A reset after this read rewrites every point with its facets.
        fence = await self._guard().capture(collection)
        by_facets: dict[tuple[tuple[str, str], ...], list[str]] = {}
        for entity_id, facets in wanted.items():
            by_facets.setdefault(tuple(sorted(facets.items())), []).append(
                self._stored_id(self._point_id(org_id, entity_type, entity_id), fence),
            )
        for facets, point_ids in by_facets.items():
            await self.vector_db_service.update_payload_by_ids(
                collection, point_ids, {f"metadata.{facet}": value for facet, value in facets}, org_id=org_id,
            )
        return len(by_facets)

    # ------------------------------------------------------------------
    # Public API — delete
    # ------------------------------------------------------------------

    async def delete_entity(self, org_id: str, entity_type: str, entity_id: str) -> None:
        """Delete a single entity point from the collection.

        Filters on the same ``(orgId, entityType, entityId)`` triple the
        point ID is derived from (see ``_point_id``) — scoping by
        ``entityId``+``orgId`` alone would also match a different-typed
        entity that happened to reuse the same graph-node key.

        Needs no embeddings, so a down or misconfigured embedding provider
        cannot fail a record delete. Raises on a store failure, so the caller
        can retry.
        """
        collection = await self.existing_collection(org_id)
        if collection is None:
            return
        filter_expr = await self.vector_db_service.filter_collection(
            must={
                "metadata.entityId": entity_id,
                "metadata.entityType": entity_type,
                "metadata.orgId": org_id,
            }
        )
        await self.vector_db_service.delete_points(collection, filter_expr)
        self.logger.info(
            "Deleted entity %s/%s from vector store", entity_type, entity_id
        )

    async def delete_entities(
        self, org_id: str, entity_type: str, entity_ids: list[str], *, precision: str | None = None,
        epoch: str | None = None,
    ) -> None:
        """Delete ``entity_ids`` of one type in one org. Raises on failure.

        With *precision*, only the points that carry that precision's tag go.

        Needs no embeddings."""
        ids = [i for i in entity_ids if i]
        # Providers drop empty filter values, which would widen the delete.
        if not org_id or not entity_type or not ids:
            return
        collection = await self.existing_collection(org_id)
        if collection is None:
            return
        await self.vector_db_service.delete_points(
            collection, await self._entities_filter(org_id, entity_type, ids, precision=precision, epoch=epoch),
        )

    async def delete_unreached_entities(
        self, org_id: str, refs: list[dict[str, Any]], unreached_lookup: UnreachedLookup,
    ) -> None:
        """Delete the points of ``refs`` (``{"id", "type"}``, the entities a
        deleted record linked to) that no live record reaches any more, as
        ``unreached_lookup`` reads it from the graph. A point still reached
        keeps its membership: it is a recall hint every search re-checks
        against the graph, and an exact one would cost a read of every record
        linked to the entity.

        The lookup runs under the entities' locks. Indexing commits a record's
        edges before it writes their points, so a record of this process linked
        to one of them shows in the lookup, or rewrites the point after the
        delete. A record indexed on another instance meanwhile can lose its
        point until it is indexed again, as in connector cleanup.

        Raises on failure so the caller can retry. Needs no embeddings.
        """
        wanted = sorted({
            (str(ref["type"]), str(ref["id"]))
            for ref in refs or []
            if isinstance(ref, dict) and ref.get("type") and ref.get("id")
        })
        if not org_id or not wanted or not await self.collection_exists():
            return
        gone: dict[str, list[str]] = {}
        async with self._delete_locks(sorted({self._entity_key(org_id, t, i) for t, i in wanted})):
            unreached = await unreached_lookup([{"id": i, "type": t} for t, i in wanted])
            # Only what was asked for: a lookup can never widen the delete.
            for entity_type, entity_id in sorted(set(unreached) & set(wanted)):
                gone.setdefault(entity_type, []).append(entity_id)
            for entity_type, entity_ids in gone.items():
                await self.delete_entities(org_id, entity_type, entity_ids)
        if gone:
            self.logger.info(
                "Deleted %d entity point(s) no record reaches any more | org=%s",
                sum(len(ids) for ids in gone.values()), org_id,
            )

    async def page_entity_points(
        self,
        org_id: str,
        entity_types: list[str],
        *,
        offset: str | None = None,
        limit: int = 500,
    ) -> tuple[list[EntityPointRef], str | None]:
        """One page of the org's points of ``entity_types``, and the offset of
        the next (``None`` at the end). Needs no embeddings."""
        if not org_id:
            raise ValueError("page_entity_points needs an org")
        collection = await self.existing_collection(org_id) if entity_types else None
        if collection is None:
            return [], None
        page = await self.vector_db_service.scroll(
            collection_name=collection,
            scroll_filter=await self.vector_db_service.filter_collection(
                must={"metadata.orgId": org_id, "metadata.entityType": list(entity_types)},
            ),
            limit=limit,
            offset=offset,
            with_payload=["metadata.entityId", "metadata.entityType", "metadata.level"],
        )
        refs = []
        for point in page.points:
            meta = _entity_metadata(point.payload)
            if meta.get("entityId") and meta.get("entityType"):
                refs.append(EntityPointRef(meta["entityType"], meta["entityId"], meta.get("level")))
        return refs, page.next_offset

    def offset_after_delete(self, next_offset: str | None, deleted: int) -> str | None:
        """``next_offset`` from ``page_entity_points`` after ``deleted`` points
        of that page were deleted (see ``IVectorDBService.scroll_offset_after_delete``)."""
        return self.vector_db_service.scroll_offset_after_delete(next_offset, deleted)

    async def delete_entities_for_org(self, org_id: str) -> None:
        """Remove ALL entity vectors for an organisation (e.g. on org deletion)."""
        try:
            collection = await self.existing_collection(org_id)
            if collection is None:
                return
            filter_expr = await self.vector_db_service.filter_collection(
                must={"metadata.orgId": org_id}
            )
            await self.vector_db_service.delete_points(collection, filter_expr)
            self.logger.info("Deleted all entity vectors for org %s", org_id)
        except Exception as exc:
            self.logger.error("Failed to delete entity vectors for org %s: %s", org_id, error_text(exc))

    async def delete_entities_by_connector(
        self,
        org_id: str,
        connector_id: str,
        record_group_ids: list[str] | None = None,
        membership_lookup: MembershipLookup | None = None,
    ) -> None:
        """Remove *connector_id*'s footprint from the entities collection.

        Taxonomy entities shared with another connector lose this connector
        and its record groups; entities that only this connector referenced,
        and its record and record-group points, are deleted.
        *record_group_ids* are the connector's record groups as the graph
        knew them before deletion; without them they are recovered from the
        connector's points.

        *membership_lookup* returns, from the graph, the connectors and record
        groups that still reach given taxonomy entities. Stored membership can
        miss a connector (two indexing workers merging concurrently), which
        makes a shared entity look exclusive; with the lookup such a point is
        rewritten from the graph instead of deleted.

        Raises on failure so the caller can report it and retry; a retry
        resumes where the previous attempt stopped. Needs no embeddings.
        """
        collection = await self.existing_collection(org_id)
        if collection is None:
            return
        await self._shrink_connector_membership(
            org_id, connector_id, record_group_ids,
            membership_lookup=membership_lookup, collection=collection,
        )
        self.logger.info(
            "Removed connector-scoped entities | org=%s connector=%s", org_id, connector_id,
        )

    async def _shrink_connector_membership(
        self,
        org_id: str,
        connector_id: str,
        record_group_ids: list[str] | None = None,
        page_size: int = 100,
        *,
        membership_lookup: MembershipLookup | None = None,
        collection: str | None = None,
    ) -> None:
        """Strip the connector from shared taxonomy points, then delete the rest.

        1. Collect the connector's record group ids: the graph's, plus those on
           its RECORD_GROUP points (and on its RECORD points when the graph
           gave none). These points are only deleted in step 3, so a retry
           after a failure still finds them.
        2. Page through the taxonomy points naming the connector. Each page is
           re-read by id under the entities' locks: a shared point gets its
           stripped membership written by id (no re-embedding), an exclusive
           one is deleted. A changed page leaves the filter, so paging starts
           over from the top and never goes deep (Redis caps search offsets at
           10k). A page the fresh read shows is already done (search lagging
           by-id writes, as on OpenSearch) is stepped past by offset.
        3. Delete what is left of the connector in one filtered call: its
           RECORD and RECORD_GROUP points, and any point without a type.
           Taxonomy points are never swept; one that a concurrently indexed
           record re-tagged with the connector is left and logged.

        The locks serialise this with writers in the same indexing process
        only; another instance can still re-tag a point between the re-read
        and the write. A point whose write does not take is written once
        more, then the cleanup raises, as it does on a full page of points
        without an id. Two cleanups of
        one connector running at once on Redis can step past each other's
        pages with a numeric offset; the second run's final check logs what
        is left.
        """
        from app.models.entities import EntityType

        collection = collection or self._collection_name_for(org_id)
        scoped_types = [EntityType.RECORD.value, EntityType.RECORD_GROUP.value]
        group_ids = set(record_group_ids or ())
        group_ids |= await self._connector_group_ids(
            collection,
            org_id,
            connector_id,
            scoped_types if record_group_ids is None else [EntityType.RECORD_GROUP.value],
            page_size,
        )

        taxonomy_filter = await self.vector_db_service.filter_collection(
            must={"metadata.orgId": org_id, CONNECTOR_IDS_FIELD: connector_id},
            must_not={"metadata.entityType": scoped_types},
        )
        # Counted per point, not per repeated page: on OpenSearch a handled
        # page keeps coming back first and is stepped past, so a stuck page
        # never repeats back to back.
        writes: Counter[str] = Counter()
        offset: str | None = None
        # Points a fresh read showed are done (stripped or gone). Search lags
        # by-id writes on OpenSearch, so they keep coming back until the next
        # refresh; skipping them costs no locks and no reads.
        handled: set[str] = set()
        while True:
            page = await self.vector_db_service.scroll(
                collection_name=collection,
                scroll_filter=taxonomy_filter,
                limit=page_size,
                offset=offset,
                with_payload=[
                    "metadata.entityId", "metadata.entityType",
                    CONNECTOR_IDS_FIELD, RECORD_GROUP_IDS_FIELD,
                ],
            )
            if not page.points:
                break
            result = await self._strip_or_delete(
                collection, page.points, org_id, connector_id, group_ids, membership_lookup,
                handled=handled, writes=writes,
            )
            if result is _Page.ALREADY_DONE:
                # Search lags by-id writes (OpenSearch refreshes every 30 s), so
                # a page this run already handled can come back; step past it.
                offset = page.next_offset
                if offset is None:
                    break
                continue
            if result is _Page.CHANGED:
                # The page left the filter; start over so paging never goes deep.
                offset = None
                continue
            # Only points without an entity id or type are on this page. A
            # short page is everything left in the filter, so the sweep below
            # removes them; a full one may hide shared points behind it.
            if len(page.points) < page_size:
                break
            raise RuntimeError(
                f"Connector cleanup found {len(page.points)} points without an entity "
                f"id or type (org={org_id} connector={connector_id})"
            )

        # Never taxonomy types: a record indexed while this ran can re-tag a
        # shared entity with the connector, and deleting it here would drop
        # every other connector's membership with it.
        shared_types = [
            t.value for t in EntityType if t.value not in scoped_types
        ]
        remaining = await self.vector_db_service.filter_collection(
            must={"metadata.orgId": org_id, CONNECTOR_IDS_FIELD: connector_id},
            must_not={"metadata.entityType": shared_types},
        )
        await self.vector_db_service.delete_points(collection, remaining)
        shared_filter = await self.vector_db_service.filter_collection(
            must={
                "metadata.orgId": org_id,
                CONNECTOR_IDS_FIELD: connector_id,
                "metadata.entityType": shared_types,
            },
        )
        leftover = await self.vector_db_service.scroll(
            collection_name=collection,
            scroll_filter=shared_filter,
            limit=1,
            with_payload=["metadata.entityId"],
        )
        if leftover.points:
            self.logger.warning(
                "Shared entities still name deleted connector %s in org %s after cleanup "
                "(re-tagged by a record indexed meanwhile); left in place",
                connector_id, org_id,
            )

    async def _connector_group_ids(
        self, collection: str, org_id: str, connector_id: str, entity_types: list[str], page_size: int,
    ) -> set[str]:
        filter_expr = await self.vector_db_service.filter_collection(
            must={
                "metadata.orgId": org_id,
                CONNECTOR_IDS_FIELD: connector_id,
                "metadata.entityType": entity_types,
            },
        )
        group_ids: set[str] = set()
        offset: str | None = None
        while True:
            page = await self.vector_db_service.scroll(
                collection_name=collection,
                scroll_filter=filter_expr,
                limit=page_size,
                offset=offset,
                with_payload=[RECORD_GROUP_IDS_FIELD],
            )
            for point in page.points:
                group_ids.update(g for g in (point.payload.get(RECORD_GROUP_IDS_FIELD) or []) if g)
            offset = page.next_offset
            if offset is None:
                return group_ids

    async def _strip_or_delete(
        self,
        collection: str,
        points: list[VectorPoint],
        org_id: str,
        connector_id: str,
        group_ids: set[str],
        membership_lookup: MembershipLookup | None = None,
        *,
        handled: set[str] | None = None,
        writes: Counter[str] | None = None,
    ) -> _Page:
        """Apply step 2 to one page.

        The page's points are read again by id under their entities' locks,
        and the stripped membership is computed from that read, not from the
        scroll: a record indexed since the page was scrolled keeps the
        connector it just added. Stripped membership is written by id, which
        every backend applies at once; a search-based update would skip a
        point rewritten since the last OpenSearch refresh.
        """
        refs = [
            (point.id, meta["entityType"], meta["entityId"])
            for point in points
            if (meta := _entity_metadata(point.payload)).get("entityId") and meta.get("entityType")
        ]
        if not refs:
            return _Page.NO_ENTITIES
        handled = handled if handled is not None else set()
        refs = [ref for ref in refs if ref[0] not in handled]
        if not refs:
            return _Page.ALREADY_DONE
        async with self._delete_locks(
            sorted({self._entity_key(org_id, entity_type, entity_id) for _, entity_type, entity_id in refs})
        ):
            fresh = {
                point.id: point.payload or {}
                for point in await self._retrieve(collection, org_id, [point_id for point_id, _, _ in refs])
            }
            stripped: dict[tuple[tuple[str, ...], tuple[str, ...]], list[str]] = {}
            exclusive: dict[str, list[str]] = {}
            for point_id, entity_type, entity_id in refs:
                payload = fresh.get(point_id)
                stored = list((payload or {}).get(CONNECTOR_IDS_FIELD) or [])
                if payload is None or connector_id not in stored:
                    # Verified done: gone, or already stripped. Only such
                    # points are skipped later; a written one is re-checked.
                    handled.add(point_id)
                    continue
                connectors = tuple(c for c in stored if c != connector_id)
                if not connectors:
                    exclusive.setdefault(entity_type, []).append(entity_id)
                    continue
                groups = tuple(g for g in (payload.get(RECORD_GROUP_IDS_FIELD) or []) if g not in group_ids)
                stripped.setdefault((connectors, groups), []).append(point_id)
            if not stripped and not exclusive:
                return _Page.ALREADY_DONE
            if writes is not None:
                exclusive_ids = {(t, e) for t, ids in exclusive.items() for e in ids}
                to_write = [p for ids in stripped.values() for p in ids]
                to_write += [point_id for point_id, t, e in refs if (t, e) in exclusive_ids]
                stuck = [p for p in to_write if writes[p] >= _CLEANUP_WRITE_ATTEMPTS]
                if stuck:
                    raise RuntimeError(
                        f"Connector cleanup made no progress on {len(stuck)} points "
                        f"(org={org_id} connector={connector_id}); a retry resumes it"
                    )
                writes.update(to_write)

            for (connectors, groups), point_ids in stripped.items():
                await self.vector_db_service.update_payload_by_ids(
                    collection, point_ids,
                    {CONNECTOR_IDS_FIELD: list(connectors), RECORD_GROUP_IDS_FIELD: list(groups)},
                    org_id=org_id,
                )
            if exclusive and membership_lookup is not None:
                exclusive = await self._rewrite_still_reached(
                    collection, org_id, exclusive, membership_lookup, connector_id, group_ids,
                    point_ids={(t, e): point_id for point_id, t, e in refs},
                )
            for entity_type, entity_ids in exclusive.items():
                filter_expr = await self._entities_filter(org_id, entity_type, entity_ids)
                await self.vector_db_service.delete_points(collection, filter_expr, refresh=True)
        return _Page.CHANGED

    async def _rewrite_still_reached(
        self,
        collection: str,
        org_id: str,
        exclusive: dict[str, list[str]],
        membership_lookup: MembershipLookup,
        connector_id: str,
        group_ids: set[str],
        point_ids: dict[tuple[str, str], str] | None = None,
    ) -> dict[str, list[str]]:
        """Rewrite, from the graph, the exclusive-looking points that other
        connectors' records still reach. Returns the ids left to delete.

        The deleted connector and its groups are dropped from what the graph
        reports (a sync racing the deletion could still name them); written
        back, they would keep the point in the cleanup filter forever."""
        graph = await membership_lookup([
            {"id": entity_id, "type": entity_type}
            for entity_type, entity_ids in exclusive.items()
            for entity_id in entity_ids
        ])
        to_delete: dict[str, list[str]] = {}
        for entity_type, entity_ids in exclusive.items():
            for entity_id in entity_ids:
                membership = graph.get((entity_type, entity_id)) or {}
                connectors = [c for c in membership.get("connectorIds") or [] if c != connector_id]
                if not connectors:
                    to_delete.setdefault(entity_type, []).append(entity_id)
                    continue
                groups = [g for g in membership.get("recordGroupIds") or [] if g not in group_ids]
                point_id = (point_ids or {}).get((entity_type, entity_id)) or self._point_id(
                    org_id, entity_type, entity_id,
                )
                await self.vector_db_service.update_payload_by_ids(
                    collection, [point_id],
                    {CONNECTOR_IDS_FIELD: connectors, RECORD_GROUP_IDS_FIELD: groups},
                    org_id=org_id,
                )
        return to_delete

    async def _entities_filter(
        self, org_id: str, entity_type: str, entity_ids: list[str], *, precision: str | None = None,
        epoch: str | None = None,
    ) -> FilterExpression:
        must: dict[str, Any] = {
            "metadata.orgId": org_id,
            "metadata.entityType": entity_type,
            "metadata.entityId": entity_ids,
        }
        if precision:
            must[EMBED_PRECISION_FIELD] = [precision]
        if epoch:
            must[EMBED_EPOCH_FIELD] = [epoch]
        return await self.vector_db_service.filter_collection(must=must)

    # ------------------------------------------------------------------
    # Public API — search
    # ------------------------------------------------------------------

    async def search_entities(
        self,
        query: str,
        org_id: str,
        accessible_record_group_ids: set[str],
        accessible_connector_ids: set[str],
        entity_types: list[str] | None = None,
        top_k: int = 10,
        score_threshold: float = _CONFIDENCE_THRESHOLD,
        *,
        allow_org_wide: bool = False,
    ) -> list[dict[str, Any]]:
        """One scoped entity search; see ``search_entities_passes``."""
        (hits,) = await self.search_entities_passes(
            query, org_id,
            [EntitySearchPass(
                frozenset(accessible_record_group_ids), frozenset(accessible_connector_ids), allow_org_wide,
            )],
            entity_types=entity_types, top_k=top_k, score_threshold=score_threshold,
        )
        return hits

    async def search_entities_passes(
        self,
        query: str,
        org_id: str,
        passes: list[EntitySearchPass],
        *,
        entity_types: list[str] | None = None,
        kinds: list[str] | None = None,
        include_named: bool = True,
        facet_requests: list[EntityFacetRequest] | None = None,
        top_k: int = 10,
        score_threshold: float = _CONFIDENCE_THRESHOLD,
    ) -> list[list[dict[str, Any]]]:
        """Semantically search for entities matching *query* once per pass,
        in a single vector request, returning one hit list per pass.

        A pass's record group and connector ids are **required** (plain id
        sets, not an ACL object; this class stays graph-free), so a direct
        call cannot silently produce an unfiltered, org-wide search. Only
        ``org_wide=True`` drops the membership filter, for callers that verify
        every hit against the graph (``app.modules.retrieval.entity_permissions``).
        Stored membership can be empty or stale, so it is a recall hint, never
        an access check. A pass with no ids and not org-wide returns no hits.

        Filter shape per pass: ``must={orgId[, entityType]}`` AND
        ``should={recordGroupIds, connectorIds}`` (at least one must match).
        There is no ``min_should_match``, since KB records have no record group
        by design and are reachable only via ``connectorIds``.

        Record titles outnumber the other entities by orders of magnitude, and
        in one pool a word shared by many titles pushed the taxonomy entities
        out (KG-14). So when both are asked for, a pass is two requests with
        half of ``top_k`` each, titles apart, merged alternately with the
        other types first. A caller that later sorts by score keeps that order
        only on ties; fused scores are ranks within each request, so the
        result stays roughly alternating.

        ``facet_requests`` add one request each per pass, after the type
        requests; with no ``entity_types`` they are the only requests. Each
        pass's list is an ``EntityPassHits`` naming the facet requests that
        came back full.

        Each hit is ``{entityId, entityType, name, canonicalName, kind, score,
        connectorIds, recordGroupIds}`` plus the point's facet fields
        (``recordType``, ``itemType``, ``groupType``) it has; aliases are a
        matching aid and are not returned (KG-17).

        Raises on a vector DB failure so callers can tell it apart from "no
        match".
        """
        await self._ensure_initialized()
        results: list[list[dict[str, Any]]] = [EntityPassHits() for _ in passes]
        if not query.strip() or not org_id or not passes:
            return results
        searchable = [
            index for index, scope in enumerate(passes)
            # No ids would leave only the org/type must-filter, silently
            # widening to an org-wide search.
            if scope.org_wide or scope.record_group_ids or scope.connector_ids
        ]
        if not searchable:
            return results
        collection = await self._read_collection(org_id)
        if collection is None:
            return results

        from app.services.vector_db.models import FusionMethod, HybridSearchRequest

        dense_vec, sparse_vec = await self._query_vectors(query)
        groups: list[tuple[Any, Any, dict[str, Any]]] = [
            (must, must_not, {})
            for must, must_not in (
                _type_groups(entity_types, by_kind=bool(kinds), include_named=include_named)
                if entity_types or not facet_requests else []
            )
        ]
        groups.extend((request.entity_type, None, _facet_must(request)) for request in facet_requests or ())
        limit = max(1, -(-top_k // len(groups)))
        facet_start = len(groups) - len(facet_requests or ())
        requests = []
        for index in searchable:
            scope = passes[index]
            should: dict[str, Any] = {}
            if scope.record_group_ids:
                should[RECORD_GROUP_IDS_FIELD] = sorted(scope.record_group_ids)
            if scope.connector_ids:
                should[CONNECTOR_IDS_FIELD] = sorted(scope.connector_ids)
            for must_types, must_not_types, facet_must in groups:
                must: dict[str, Any] = {"metadata.orgId": org_id, **facet_must}
                if must_types is not None:
                    must["metadata.entityType"] = must_types  # list → "any of" filter
                if kinds and must_types == ["named_entity"]:
                    must["metadata.kind"] = list(kinds)
                filter_kwargs: dict[str, Any] = {"must": must, "should": should}
                if must_not_types is not None:
                    filter_kwargs["must_not"] = {"metadata.entityType": must_not_types}
                requests.append(HybridSearchRequest(
                    dense_query=dense_vec,
                    sparse_query=sparse_vec,
                    text_query=query,
                    filter=await self.vector_db_service.filter_collection(**filter_kwargs),
                    limit=limit,
                    fusion_method=FusionMethod.RRF,
                    with_payload=True,
                ))
        try:
            with degraded_notice.collect() as cut_reasons:
                batch = await query_nearest_points_with_retry(
                    self.vector_db_service, collection, requests, logger=self.logger,
                )
        except Exception as exc:
            self.logger.error(
                "Entity search failed org=%s passes=%d query_chars=%d: %s",
                org_id, len(requests), len(query), error_text(exc),
            )
            await self._search_failed(collection)
            raise
        batch = list(batch or [])
        for position, index in enumerate(searchable):
            replies = batch[position * len(groups):(position + 1) * len(groups)]
            per_group = [
                [self._search_hit(hit) for hit in hits if hit.score >= score_threshold]
                for hits in replies
            ]
            # Counted after the score floor: a point below the last one returned scores no higher, so a request cut by
            # the floor left nothing above it unreturned. A request the store cut short (its time limit) may have left
            # any point unreturned, like a full one. A cut that left a request with no hits to flag is noted for the
            # batch only, so then every facet request counts as cut.
            full = frozenset(
                i - facet_start for i in range(facet_start, len(groups))
                if len(per_group[i]) >= limit or cut_reasons or any(hit.degraded for hit in replies[i])
            )
            results[index] = EntityPassHits(_interleave(per_group)[:top_k], full_facet_requests=full)
        return results

    async def dense_similarities(self, query: str, texts: list[str]) -> list[float]:
        """Cosine similarity of ``query`` to each of ``texts`` under the dense model
        that embeds the stored entities. Search scores are rank fused, so they
        cannot say how close a hit really is."""
        if not texts:
            return []
        await self._ensure_initialized()
        query_vec, _ = await self._query_vectors(query)
        query_norm = math.sqrt(math.sumprod(query_vec, query_vec)) or 1.0
        # The bundled server has it (asked by name: the model may be wrapped). ``_embed`` would queue behind every indexing batch
        # there, and its thread waits on after the caller gave up: a few searches would hold every worker thread of the process.
        embed_now = getattr(self._dense_embeddings, "aembed_documents_now", None) or self._embed
        return [
            math.sumprod(query_vec, vec) / (query_norm * (math.sqrt(math.sumprod(vec, vec)) or 1.0))
            for vec in await embed_now(texts)
        ]

    async def _search_failed(self, collection: str) -> None:
        # Checked again on the next use: it may have been dropped or recreated.
        self._ready_collections.discard(collection)
        await self._reset_if_collection_changed(collection)

    @staticmethod
    def _search_hit(hit: SearchResult) -> dict[str, Any]:
        meta = _entity_metadata(hit.payload)
        return {
            "entityId": meta.get("entityId"),
            "entityType": meta.get("entityType"),
            "name": meta.get("name", hit.payload.get("page_content", "")),
            "canonicalName": meta.get("canonicalName"),
            "kind": meta.get("kind"),
            **{facet: meta[facet] for facet in ENTITY_FACET_FIELDS if meta.get(facet)},
            "score": round(hit.score, 4),
            "connectorIds": hit.payload.get(CONNECTOR_IDS_FIELD) or [],
            "recordGroupIds": hit.payload.get(RECORD_GROUP_IDS_FIELD) or [],
        }

    async def _query_vectors(self, query: str) -> tuple[list[float], Any]:
        """Dense and sparse vectors for ``query``, cached: one entity search
        runs up to three passes over the same query."""
        # Keyed by the text the dense model sees, so toggling the instruction can't serve a stale vector.
        text = instruct_query(self._dense_embeddings, query)
        cached = self._query_vector_cache.get(text)
        if cached is not None:
            self._query_vector_cache.move_to_end(text)
            return cached
        generation = self._generation
        embeddings = self._dense_embeddings
        if isinstance(embeddings, EmbeddingServerEmbeddings):
            dense_vec = await asyncio.to_thread(embeddings.embed_query, text)
        else:
            # The model is built without SDK retries (it is shared with indexing): a remote provider's transient failure is
            # repeated by the gateway, the one retry layer, instead of escaping from the first 503.
            dense_vec = await get_embedding_gateway().call(lambda: asyncio.to_thread(embeddings.embed_query, text))
        [sparse_vec] = await self._embed_sparse([query])
        if generation != self._generation:
            # The store reset while this was in flight: the vector is the old
            # model's, and cached it would fail every later search for the text.
            return dense_vec, sparse_vec
        self._query_vector_cache[text] = (dense_vec, sparse_vec)
        if len(self._query_vector_cache) > _QUERY_VECTOR_CACHE_SIZE:
            self._query_vector_cache.popitem(last=False)
        return dense_vec, sparse_vec

    async def find_candidates(
        self,
        names: list[str],
        org_id: str,
        entity_type: str,
        level: str | None = None,
        *,
        k: int = 3,
    ) -> list[list[dict[str, Any]]]:
        """Up to ``k`` nearest existing entities for each of ``names``, best
        first, within one org, one entity type and (for subcategories) one
        level.

        Used by ``app.modules.entity_resolution`` to pick the candidates
        offered to the merge-decision model. There is deliberately no score
        threshold: the model decides, so the ranking only has to get the
        right node into the first ``k``. Hybrid dense + BM25 with RRF is used
        for that, since lexical near-variants are the common case.

        Returns one list per input name, empty when the name is blank or no
        point of that type/level exists yet. Raises on a vector DB failure so
        the caller can count it and fall back.
        """
        await self._ensure_initialized()
        cleaned = [(name or "").strip() for name in names]
        results: list[list[dict[str, Any]]] = [[] for _ in cleaned]
        if not org_id or not entity_type or k < 1:
            return results
        indices = [i for i, name in enumerate(cleaned) if name]
        if not indices:
            return results
        collection = await self._read_collection(org_id)
        if collection is None:
            return results

        texts = [cleaned[i] for i in indices]
        dense_vecs = await self._embed(texts)
        sparse_vecs = await self._embed_sparse(texts)

        must_conditions: dict[str, Any] = {
            "metadata.orgId": org_id,
            "metadata.entityType": entity_type,
        }
        if level:
            must_conditions["metadata.level"] = level
        filter_expr = await self.vector_db_service.filter_collection(must=must_conditions)

        from app.services.vector_db.models import FusionMethod, HybridSearchRequest

        # Over-fetched: a hit that fails the checks below is skipped, and
        # must not cost the name one of its k candidates.
        requests = [
            HybridSearchRequest(
                dense_query=dense,
                sparse_query=sparse,
                text_query=text,
                filter=filter_expr,
                limit=k * _CANDIDATE_OVERFETCH,
                fusion_method=FusionMethod.RRF,
                with_payload=True,
            )
            for text, dense, sparse in zip(texts, dense_vecs, sparse_vecs)
        ]
        try:
            batch_results = await query_nearest_points_with_retry(
                self.vector_db_service, collection, requests, logger=self.logger,
            )
        except Exception:
            await self._search_failed(collection)
            raise

        for position, index in enumerate(indices):
            hits = batch_results[position] if position < len(batch_results) else []
            seen: set[str] = set()
            for hit in hits:
                meta = _entity_metadata(hit.payload)
                if meta.get("orgId") != org_id or meta.get("entityType") != entity_type:
                    continue
                if (meta.get("level") or None) != (level or None):
                    continue
                entity_id = meta.get("entityId")
                if not entity_id or entity_id in seen:
                    continue
                seen.add(entity_id)
                results[index].append({
                    "entityId": entity_id,
                    "entityType": meta.get("entityType"),
                    "name": meta.get("name") or hit.payload.get("page_content") or entity_id,
                    "aliases": list(meta.get("aliases") or []),
                    "level": meta.get("level"),
                    "score": round(hit.score, 4),
                })
                if len(results[index]) == k:
                    break
        return results
