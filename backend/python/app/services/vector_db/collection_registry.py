"""CollectionRegistry: owns vector DB collection lifecycle on top of a strategy.

Orchestration only. The three things every strategy needs, regardless of how
many collections it produces, are each owned elsewhere:

- *which name* — ``CollectionStrategy`` (pure), reached through
  ``resolve_write_collection_name`` so validation and sanitization happen once
- *what we manage* — ``CollectionManifestStore`` (TTL-cached, merge-on-write)
- *does it exist right now* — ``_ExistenceCache`` below, a short-TTL memo that
  keeps steady-state indexing from round-tripping to the vector DB per record

What is left here is the sequencing: resolve, create on first use, verify the
dimension, ensure payload indexes, record what we created, and — on the delete
path — establish the one data-dependent fact a strategy may not compute for
itself before asking it what to do.

Point-level deletion (the safe, graph-verified VRID dance) stays in
``IndexingPipeline``, where the graph provider already lives; this registry
only resolves *which* collection(s) an operation targets and executes the
uncontroversial collection-level operations.
"""

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from app.core.org_context import for_org, spawn_detached, spawn_in_request
from app.exceptions.indexing_exceptions import VectorStoreError
from app.services.permissions.mode import scope_fields_enabled
from app.services.vector_db.collection_epoch import Fence
from app.services.vector_db.collection_manifest import (
    CollectionManifestStore,
    ManagedCollection,
)
from app.services.vector_db.collection_pin import CollectionPinStore
from app.services.vector_db.collections import (
    FIXED_NAME_TYPES,
    CollectionType,
    sanitize_collection_name,
)
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    CONTENT_REV_FIELD,
    EMBED_KEY_FIELD,
    PAYLOAD_KEYWORD_INDEXES,
    SCOPE_INTEGER_INDEXES,
    SCOPE_KEYWORD_INDEXES,
)
from app.services.vector_db.embed_probe import ProbeResult, Verdict, probe_collection
from app.services.vector_db.embedder_fingerprint import (
    REPAIR_COMMAND,
    EmbedderLabelMissingError,
    EmbedderMismatchError,
    same_embedder,
)
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.memory_fields import MEMORY_PAYLOAD_INDEXES
from app.services.vector_db.models import CollectionConfig, MemoryTier
from app.services.vector_db.pgvector.scope import ambient_org
from app.services.vector_db.precision_guard import PrecisionGuard
from app.services.vector_db.search_retry import (
    VectorSearchUnavailableError,
    classify_search_error,
    store_unavailable,
)
from app.services.vector_db.strategy import (
    CollectionStrategy,
    DeleteAction,
    DeleteContext,
    DeleteScope,
    QueryContext,
    RecordContext,
    resolve_write_collection_name,
)
from app.utils.embedding_model_name import normalize_embedding_model_name
from app.utils.error_class import error_text, log_failure
from app.utils.logging_fields import log_event, log_once

# How long a periodic listing waits before it tries to rebuild a kept manifest entry again.
_KEPT_RETRY_SECONDS = 600.0
_EXISTENCE_CACHE_TTL_SECONDS = 60
# How long the width of the existing records collections is reused when an Ollama
# embedding client is resolved (a rebuild in another process is seen within this).
_RESOLVED_DIMENSION_TTL = 30
# How long a read waits for the store to say what a collection is, before the search itself. The clients' own timeout
# (300 s by default) would use up the request's deadline, and the search would blame its filters for a store that is down.
_READ_CHECK_SECONDS = 5.0

# Signature of the optional probe that answers "is this connector the last one
# writing to `collection_name`?". Only a multi-collection strategy needs the
# answer; see CollectionRegistry.resolve_delete_scope.
LivenessProbe = Callable[[DeleteContext, str], Awaitable[bool]]


_FLIGHT_GENERATION_RETRIES = 3
_SECOND_RESET_ATTEMPTS = 3
# Rewrites of a collection's label after a later relabel moved its epoch, while further relabels keep moving it.
_LABEL_REPAIR_ATTEMPTS = 3
_SECOND_RESET_WAITS = (0.2, 1.0)
_FENCE_FIELDS = frozenset({CONTENT_REV_FIELD, EMBED_KEY_FIELD})
# After a payload index could not be made, how long a collection waits before it is tried again: doubled on each
# failure up to the cap, so a store that keeps failing is asked a few times an hour, not on every write.
_INDEX_RETRY_BASE_SECONDS = 60.0
_INDEX_RETRY_MAX_SECONDS = 900.0
# The share of each wait that is random (the wait is drawn from the top of this share down to full length), so processes
# that failed together do not all come back at the same second.
_INDEX_RETRY_JITTER = 0.5
# How long a collection seen with every managed index is trusted to still have them. A collection dropped and made again
# under the same name and width, while this process was not looking, looks the same as the one it saw; after this long
# the next ensure reads the store again (one read; only what is missing is created).
_INDEX_OBSERVATION_TTL_SECONDS = 600.0


def sets_ollama_dimension(config: dict[str, Any]) -> bool:
    """Whether ``config`` is an Ollama model with a saved output dimension.

    That setting used to be ignored, so the collections can have another width. The client then follows them
    until an explicit rebuild (``CollectionRegistry.resolve_embedding_config``); no other model needs that.
    """
    return config.get("provider") == "ollama" and (config.get("configuration") or {}).get("dimensions") not in (None, "", 0)


def width_scope(vector_db_service: IVectorDBService) -> str | None:
    """The org whose width a collection read reports, for a provider with one embedding space per org; None elsewhere."""
    capabilities = vector_db_service.get_capabilities()
    return ambient_org() if getattr(capabilities, "spaces_per_org", False) is True else None


@dataclass(frozen=True)
class UnnamedAssessment:
    """What the vectors of a collection whose entry names no model say about one model, and what the epoch says.
    ``probe`` is None when the collection does not exist."""

    probe: ProbeResult | None
    epoch_model: str | None
    epoch_conflict: bool


def lost_label(entry: ManagedCollection) -> bool:
    """Whether ``entry`` is a records collection whose entry names no model: what the heal and the repair command restore.

    Records only. The memory collection names no model on purpose where the store keeps one embedding space per org
    (``MemoryIndex``: the model is each org's space's), and its points carry no record or block id to sample by; adoption,
    which wrote the entries that lost their model, adopts records collections only.
    """
    return entry.collection_type == CollectionType.RECORDS.value and not entry.embedding_model


@dataclass
class HealReport:
    """What one start-up heal did: the collections it named, and those a failed read skipped (worth another try)."""

    healed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    unreadable: bool = False  # the manifest itself could not be read: nothing was tried


# The start-up heal's bound on one collection's scan; past it the repair command, which scans everything, decides.
HEAL_SCAN_MAX_POINTS = 100_000
HEAL_SCAN_MAX_SECONDS = 30.0


def _heal_refusal(found: UnnamedAssessment, org_ids: list[str]) -> str | None:
    """Why the start-up heal does not name the model, or None when it may."""
    probe = found.probe
    if not org_ids:
        return "no_orgs"
    if found.epoch_conflict:
        return "epoch_binds_another_model"
    if probe.verdict is not Verdict.PASS:  # a capped scan is inconclusive with reason scan_capped
        return probe.reason or probe.verdict.value
    return None


@dataclass(frozen=True)
class _ExistenceEntry:
    """A cached "this collection exists" observation.

    ``dimension`` is the vector width verified when the entry was written, or
    ``None`` when existence was confirmed without checking it (the read path
    does not know or care about the dimension). Keeping it on the entry is what
    stops a cached existence hit from also short-circuiting the write path's
    dimension check after an embedding-model swap.
    """

    checked_at: float
    dimension: int | None = None
    # The embedding model the write path validated against the manifest: another model with the same width is checked again.
    embedding_model: str | None = None


class _ExistenceCache:
    """Short-TTL memo of "this collection exists (at this width)"."""

    def __init__(self, ttl_seconds: float = _EXISTENCE_CACHE_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._entries: dict[str, _ExistenceEntry] = {}
        self.generation = 0

    def is_fresh(self, name: str) -> bool:
        return self._fresh(name) is not None

    def matches_dimension(self, name: str, dimension: int, embedding_model: str | None = None) -> bool:
        """True only when the cache also proves the width still matches.

        An entry written by the read path (dimension ``None``) deliberately
        does not satisfy this: the write path must re-verify, or an embedding
        model swapped mid-process would upsert the new width into the old
        collection for up to a full TTL.
        """
        return _matches(self._fresh(name), dimension, embedding_model)

    def stale_matches_dimension(self, name: str, dimension: int, embedding_model: str | None = None) -> bool:
        """True when an entry past its TTL still records this width and model (what a refresh in flight may be served from)."""
        return _matches(self._entries.get(name), dimension, embedding_model)

    def mark(self, name: str, dimension: int | None = None, embedding_model: str | None = None) -> None:
        self._entries[name] = _ExistenceEntry(
            checked_at=time.monotonic(), dimension=dimension, embedding_model=embedding_model
        )

    def invalidate(self, name: str) -> None:
        self._entries.pop(name, None)
        # A check that began before this (a flight in progress) saw the collection as it was: its answer is not for what follows.
        self.generation += 1

    def forget(self, name: str) -> None:
        """Drop an entry without ending the generation (what a caller does with an answer it found stale)."""
        self._entries.pop(name, None)

    def _fresh(self, name: str) -> _ExistenceEntry | None:
        entry = self._entries.get(name)
        if entry is None:
            return None
        if (time.monotonic() - entry.checked_at) >= self._ttl:
            return None
        return entry


def _matches(entry: _ExistenceEntry | None, dimension: int, embedding_model: str | None) -> bool:
    return (
        entry is not None
        and entry.dimension == dimension
        and normalize_embedding_model_name(entry.embedding_model) == normalize_embedding_model_name(embedding_model)
    )


class _IndexRetryBackoff:
    """Per collection: when its payload indexes may be tried again after a failure."""

    def __init__(
        self,
        base_seconds: float = _INDEX_RETRY_BASE_SECONDS,
        max_seconds: float = _INDEX_RETRY_MAX_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        jitter: float = _INDEX_RETRY_JITTER,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self._base = base_seconds
        self._max = max_seconds
        self._clock = clock
        self._jitter = jitter
        self._rng = rng
        self._failures: dict[str, int] = {}
        self._next_at: dict[str, float] = {}

    def failing(self, name: str) -> bool:
        return name in self._failures

    def due(self, name: str) -> bool:
        return self._clock() >= self._next_at.get(name, float("-inf"))

    def failed(self, name: str) -> None:
        count = self._failures.get(name, 0) + 1
        self._failures[name] = count
        # The exponent is capped: a long run of failures must not build a huge integer before min() clips it.
        wait = min(self._max, self._base * 2 ** min(count - 1, 32))
        self._next_at[name] = self._clock() + wait * (1.0 - self._jitter * self._rng())

    def succeeded(self, name: str) -> None:
        self._failures.pop(name, None)
        self._next_at.pop(name, None)


class _IndexObservations:
    """Per collection: the payload indexes this process saw complete, for a bounded time, and a reset count.

    ``forget`` (an invalidation or a drop) moves the count on, so an ensure that started before it and finishes
    after records nothing: it proved the indexes of a collection that is gone, not of the one now under the name.
    """

    def __init__(
        self, ttl_seconds: float = _INDEX_OBSERVATION_TTL_SECONDS, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._seen: dict[str, tuple[frozenset[str], float]] = {}
        self._resets: dict[str, int] = {}

    def covers(self, name: str, wanted: frozenset[str]) -> bool:
        seen = self._seen.get(name)
        return seen is not None and self._clock() - seen[1] < self._ttl and seen[0] >= wanted

    def generation(self, name: str) -> int:
        return self._resets.get(name, 0)

    def forget(self, name: str) -> None:
        self._seen.pop(name, None)
        self._resets[name] = self.generation(name) + 1

    def record(self, name: str, fields: frozenset[str]) -> None:
        self._seen[name] = (fields, self._clock())


def _placed(schema: dict, run: "_IndexEnsureRun") -> dict:
    """``schema`` with the run's placement: its tier, or on_disk for a keyword index of a new collection."""
    if run.memory is not None:
        return {**schema, "memory": run.memory.value}
    if run.on_disk and schema.get("type") == "keyword":
        return {**schema, "on_disk": True}
    return schema


class _IndexEnsureRun:
    """One payload-index ensure in flight: the observation generation it started under, and the memory tier its
    remaining creates carry (a caller that joins may supply it). ``on_disk``: the collection was just created, so a
    keyword index without a tier is created memory-mapped rather than in process memory."""

    def __init__(self, generation: int, memory: MemoryTier | None, *, on_disk: bool = False) -> None:
        self.generation = generation
        self.memory = memory
        self.on_disk = on_disk
        self.task: asyncio.Task[None]


class CollectionRegistry:
    def __init__(
        self,
        vector_db_service: IVectorDBService,
        strategy: CollectionStrategy,
        collection_config_factory: Callable[[int], CollectionConfig],
        manifest_store: CollectionManifestStore,
        logger,
        liveness_probe: LivenessProbe | None = None,
        max_collections_advisory: int | None = None,
    ) -> None:
        self._vector_db_service = vector_db_service
        self._strategy = strategy
        self._collection_config_factory = collection_config_factory
        self._manifest_store = manifest_store
        self._logger = logger
        # When a kept manifest entry could last not be rebuilt, by collection: a periodic listing tries again only after
        # _KEPT_RETRY_SECONDS (the manifest is listed every few seconds); a strict caller always tries.
        self._kept_tried: dict[str, float] = {}
        self._liveness_probe = liveness_probe
        # Just the number, not the whole capabilities object: the registry has
        # no other reason to know what the provider supports.
        self._max_collections_advisory = max_collections_advisory
        self._existence = _ExistenceCache()
        # Per org where each org has its own embedding space, else under None (see width_scope).
        self._resolved_dimensions: dict[str | None, tuple[float, int | None]] = {}
        # One slow-path run per collection and width at a time (see ensure_collection), and the refreshes kept running behind
        # the callers that were served from an expired entry.
        self._flights: dict[tuple[str, int, str | None, str | None, int], asyncio.Future[str]] = {}
        self._refreshes: set[asyncio.Task[None]] = set()
        listen = getattr(type(vector_db_service), "add_space_replaced_listener", None)
        if callable(listen):
            listen(vector_db_service, self.replace_stale_org_pin)
        # Collections whose lexical scoring this process has already brought up
        # to date, so the write path asks the vector DB once, not every TTL.
        self._lexically_reconciled: set[str] = set()
        # Collections whose resume-fence indexes could not be created. Resuming queries
        # those fields, so it is off for them until a later ensure succeeds.
        self._fence_missing: set[str] = set()
        # Collections whose payload indexes this process has seen complete, so the existence re-check every TTL
        # does not ask the store again until the observation expires.
        self._indexed = _IndexObservations()
        self._index_retry = _IndexRetryBackoff()
        self._index_retries: dict[str, asyncio.Task[None]] = {}
        # One payload-index ensure per collection at a time: callers that arrive while it runs wait for its outcome.
        self._index_ensures: dict[tuple[str, asyncio.AbstractEventLoop], _IndexEnsureRun] = {}
        # A new collection's index placement (tier, on_disk), kept until all its indexes exist: a retry after a failed
        # create (a later ensure without it) still places the ones left. Keyed to the observation generation, so a
        # drop or recreate under the name ends it.
        self._pending_placement: dict[str, tuple[int, MemoryTier | None, bool]] = {}

    @property
    def strategy(self) -> CollectionStrategy:
        """The resolved strategy, for collaborators that only need name resolution.

        Handing out the strategy rather than a second one built from config
        keeps every component in a process agreeing on where a record's points
        live — a dedup check that disagreed with the write path would skip
        indexing a record whose vectors were never written.
        """
        return self._strategy

    @property
    def strategy_name(self) -> str:
        return self._strategy.strategy_name()

    @property
    def manifest_store(self) -> CollectionManifestStore:
        return self._manifest_store

    def resolve_write_collection(self, ctx: RecordContext) -> str:
        """Name this context resolves to. Pure, validated, sanitized, no I/O."""
        return resolve_write_collection_name(self._strategy, ctx)

    # ------------------------------------------------------------------
    # Manifest
    # ------------------------------------------------------------------

    async def resolve_embedding_config(
        self, config: dict[str, Any], *, rebuild: bool = False
    ) -> dict[str, Any]:
        """Keep Ollama's previously ignored dimension setting upgrade-safe.

        Indexing and retrieval must request the same width. Existing record
        collections take precedence until an explicit rebuild changes them;
        never rewrite the saved setting or recreate collections here.

        ``rebuild=True`` is for the explicit rebuild itself: the collections are
        about to be dropped, so the configured width is the target and is
        returned untouched.
        """
        if rebuild or not sets_ollama_dimension(config):
            return config
        dimension = await self._existing_records_dimension()
        if dimension is None:
            return config
        return {**config, "configuration": {**config["configuration"], "dimensions": dimension}}

    async def _existing_records_dimension(self) -> int | None:
        """The single width of the existing records collections, or None.

        Memoised for a short time so a search does not read every collection;
        a rebuild in this process clears it, and one in another process is seen
        within ``_RESOLVED_DIMENSION_TTL`` seconds. A collection whose info
        cannot be read is logged and skipped while another one is readable (it does
        not decide the width, and a later write to it still meets the dimension guard);
        when none is readable the read error is raised, never the configured width. Two readable
        collections that disagree raise.
        """
        org = width_scope(self._vector_db_service)
        while True:
            # A rebuild in this process replaces the dict, so a scan it overtook is neither returned nor kept.
            resolutions = self._resolved_dimensions
            now = time.monotonic()
            cached = resolutions.get(org)
            if cached is not None and now - cached[0] < _RESOLVED_DIMENSION_TTL:
                return cached[1]
            try:
                resolved = await self._scan_records_dimension()
            except Exception:
                if resolutions is self._resolved_dimensions:
                    raise
                continue
            if resolutions is self._resolved_dimensions:
                for key in [k for k, (at, _) in resolutions.items() if now - at >= _RESOLVED_DIMENSION_TTL]:
                    del resolutions[key]
                resolutions[org] = (now, resolved)
                return resolved

    async def _scan_records_dimension(self) -> int | None:
        managed = await self.list_managed_collections(fresh=True, strict=True)
        dimensions: set[int] = set()
        unreadable: list[tuple[str, Exception]] = []
        for entry in managed:
            if entry.collection_type != CollectionType.RECORDS.value:
                continue
            try:
                dimension = await self._existing_dimension(entry.name)
            except Exception as exc:  # One unreadable collection must not block the others
                unreadable.append((entry.name, exc))
                continue
            if dimension is not None:
                dimensions.add(dimension)
        if unreadable and not dimensions:
            # Nothing readable to follow: the configured width could contradict the
            # unreadable collections, so do not guess (and do not memoise the guess).
            raise unreadable[-1][1]
        for name, exc in unreadable:
            log_failure(self._logger, "collection.dimension.read_failed", exc, include_error_text=False, collection=name)
        if len(dimensions) > 1:
            raise VectorStoreError(
                "Existing Ollama collections have different dimensions; "
                "complete an explicit embedding rebuild before continuing."
            )
        return next(iter(dimensions), None)

    async def list_managed_collections(
        self, *, fresh: bool = False, strict: bool = False, raise_if_unreadable: bool = False
    ) -> list[ManagedCollection]:
        """Every collection this registry manages.

        Self-heals an empty manifest by adopting the strategy's collection when
        it already exists in the vector DB, so callers can treat this as the
        authoritative enumeration on deployments that upgraded into the
        registry as well as on fresh ones.

        Pass ``fresh=True`` from anything that drops or recreates collections:
        acting on a stale view there destroys data.

        Pass ``strict=True`` from a delete path. Adoption failing and the
        deployment genuinely having no collections both end in an empty list,
        and a delete has to tell them apart: one is a no-op to be acked, the
        other must be retried. ``strict`` re-raises instead of degrading.

        Pass ``raise_if_unreadable=True`` from a periodic check that would take
        an unreadable store for "no collections": it raises when the manifest
        cannot be read, and stays lenient about a malformed entry and a failed
        adoption probe, which ``strict`` refuses.
        """
        # strict reaches the manifest read too, not only the adoption probe:
        # the manifest lives in the KV store, whose reads answer a failure as
        # "empty", so an unreadable store would otherwise reach callers as a
        # deployment with nothing in it.
        try:
            managed = await self._manifest_store.list(fresh=fresh, strict=strict, raise_if_unreadable=raise_if_unreadable)
        except ValueError:
            # A strict read refuses an entry it cannot read. One that names its model is rebuilt first (with that model),
            # and only then is the refusal final: otherwise it would block deletes, rebuilds and model changes for good.
            await self._manifest_store.list(fresh=True)  # what the store holds, read leniently
            # Anything else it could not use stands: a rebuild's write would repair it away, and a strict reader that
            # then never saw that collection (an org erase, say) would leave its points behind.
            if self._manifest_store.unusable_besides_kept() or not await self._restore_kept_entries(strict=True):
                raise
            managed = await self._manifest_store.list(fresh=True, strict=True)
        else:
            if self._manifest_store.kept() and await self._restore_kept_entries(strict=strict):
                managed = await self._manifest_store.list(fresh=True, strict=strict, raise_if_unreadable=raise_if_unreadable)
        if managed:
            return managed
        try:
            await self._adopt_untracked_collections()
        except Exception as e:
            if strict:
                raise
            # Enumeration must not become a hard dependency on vector DB
            # reachability; callers degrade to "nothing managed".
            # Driver text is content, and this runs on every listing of an empty manifest: one line a minute at most.
            if log_once("vector.manifest.adoption_probe_failed", 60.0):
                log_failure(self._logger, "vector.manifest.adoption_probe_failed", e, include_error_text=False)
        return await self._manifest_store.list(fresh=True, strict=strict, raise_if_unreadable=raise_if_unreadable)

    async def _restore_kept_entries(self, *, strict: bool) -> bool:
        """Rebuild each entry the manifest cannot read but that names its model, with that model, its collection type,
        the collection's width as the vector store reports it and this registry's strategy. Answers whether it wrote.

        Until then a strict reader refuses (it acts on what is missing), and the entry is the only statement of which
        model built the collection: it is neither dropped nor left to block deletes and rebuilds for good. The write goes
        through only while the stored value is still the one read. An entry whose type is unknown, or whose collection
        is gone, is left as it is: ``forget`` removes it with its collection.
        """
        restored = False
        now = time.monotonic()
        for name, kept in self._manifest_store.kept().items():
            if not kept.collection_type:
                continue
            if not strict and now - self._kept_tried.get(name, -_KEPT_RETRY_SECONDS) < _KEPT_RETRY_SECONDS:
                continue
            self._kept_tried[name] = now
            try:
                dimension = await self._existing_dimension(name)
                if dimension is None:
                    continue
                written = await self._manifest_store.record(
                    ManagedCollection(
                        name=name,
                        collection_type=kept.collection_type,
                        embedding_dimension=dimension,
                        # The strategy the entry names, so a retired strategy's collection is still dropped as one.
                        strategy_name=kept.strategy_name or self.strategy_name,
                        embedding_model=kept.embedding_model,
                    ),
                    only_if_still=kept,
                    # Its own entry only: the repair a write runs would drop other unreadable content, which a strict
                    # reader (an org erase) must still refuse on rather than never see.
                    repair=False,
                )
            except Exception as e:
                if strict:
                    raise
                # Driver and store error text is content; the level is the failure's class (an outage warns, a bug errs).
                log_failure(
                    self._logger, "vector.manifest.entry_rebuild_failed", e, include_error_text=False, collection=name
                )
                continue
            if written:
                restored = True
                self._kept_tried.pop(name, None)
                log_event(self._logger, "vector.manifest.entry_rebuilt", collection=name, embedding_model=kept.embedding_model)
        return restored

    async def _adopt_untracked_collections(self) -> None:
        """Bring pre-manifest collections under management, once.

        The manifest is only ever written by ``ensure_collection`` on the
        indexing write path. A deployment that upgraded into the registry
        therefore has a live collection and an empty manifest — and every
        consumer of ``list_managed_collections`` (the model-change guard, the
        rebuild flow) would see "nothing to do" and silently skip the
        collection that actually holds all the data. Adopting here rather than
        at each call site means there is no second place to forget.

        Only possible for an org-agnostic strategy. Under one whose naming
        depends on record context there is no single name to probe, and
        inventing one would adopt a collection that does not exist.
        """
        if self._strategy.required_axes:
            self._logger.debug(
                "Skipping untracked-collection adoption: strategy '%s' names "
                "collections from record context, so there is no default to probe",
                self.strategy_name,
            )
            return

        # Records only. The entity index is EntityVectorStore's: it creates,
        # recreates and refills that collection itself. Adopted here, it was
        # dropped by every rebuild of the records collections, and whether it
        # was adopted depended on which collections existed at the instant the
        # manifest was first found empty.
        collection_type = CollectionType.RECORDS
        name = self.resolve_write_collection(
            RecordContext(org_id="", collection_type=collection_type)
        )
        dimension = await self._existing_dimension(name)
        if dimension is None:
            return
        # Only if still absent: the empty manifest that led here may have been a read that failed (a non-strict list
        # answers a store failure as empty), and replacing the entry with this one, which names no model, made every
        # search of a Private install refuse the collection as built by another model.
        added = await self._manifest_store.record(
            ManagedCollection(
                name=name,
                collection_type=collection_type.value,
                embedding_dimension=dimension,
                strategy_name=self.strategy_name,
            ),
            only_if_absent=True,
        )
        if not added:
            # The entry was there after all: the empty manifest that led here was a read that failed or was stale.
            self._logger.debug("Collection '%s' is already in the manifest; adoption left its entry as it is", name)
            return
        self._logger.info(
            "Adopted pre-existing collection '%s' (dimension %s) into the manifest",
            name,
            dimension,
        )

    # ------------------------------------------------------------------
    # Write-path lifecycle
    # ------------------------------------------------------------------

    def build_collection_config(self, embedding_size: int) -> CollectionConfig:
        """The exact config this registry creates collections with.

        Public so a caller that reconciles an existing collection toward the
        managed layout describes the same target the registry would create,
        instead of assembling a second, drifting copy of it.
        """
        return self._collection_config_factory(embedding_size)

    async def ensure_collection(self, ctx: RecordContext, embedding_size: int) -> str:
        """Resolve ``ctx`` to a collection name, creating it on first use.

        Byte-identical to the pre-strategy behaviour under
        ``SingleCollectionStrategy``: always the same name, dimension checked
        against the existing collection, payload indexes ensured.

        The check is shared. Every record in flight asks this, and when the entry expired each of them used
        to run the whole check at once (the collection read, the payload indexes, and a fresh read of the
        manifest under its lock, one caller after the other): a stall of tens of seconds on a loaded
        store, every minute, for all slots together. Now one caller runs it; callers that arrive
        meanwhile either wait for that run (nothing is known of the collection yet) or, when an expired entry
        still records the width they need, go on with it while the refresh runs behind them. A refresh that
        fails or finds the collection changed drops the entry, so the next caller checks for itself.
        """
        name = self.resolve_write_collection(ctx)
        if self._existence.matches_dimension(name, embedding_size, ctx.embedding_model):
            self._retry_payload_indexes_later(name)
            return name
        for _ in range(_FLIGHT_GENERATION_RETRIES):
            generation = self._existence.generation
            # A flight is shared only within one generation: a drop or recreate (invalidate) ends it for newcomers.
            key = (name, embedding_size, ctx.embedding_model, ctx.org_id, generation)
            flight = self._flights.get(key)
            if self._existence.stale_matches_dimension(name, embedding_size, ctx.embedding_model):
                # Intended: an entry past its TTL that records this width answers while one caller refreshes it. A collection
                # deleted from outside meanwhile makes this attempt's write fail once (a transient error the record's retry
                # follows, after the refresh has recreated it): the same exposure a fresh entry already had for its whole TTL.
                if flight is None:
                    self._start_refresh(key, ctx, embedding_size)
                return name
            if flight is None:
                flight = self._start_flight(key, ctx, embedding_size)
            result = await asyncio.shield(flight)
            if self._existence.generation == generation:
                return result
            # The collection was dropped or recreated while the check ran: what it found (and marked) is not current.
            self._existence.forget(name)
        return await self._ensure_collection_checked(ctx, embedding_size)

    def _start_flight(self, key: tuple[str, int, str | None, int], ctx: RecordContext, embedding_size: int) -> "asyncio.Future[str]":
        flight = spawn_in_request(self._ensure_collection_checked(ctx, embedding_size))
        self._flights[key] = flight

        def done(finished: "asyncio.Future[str]") -> None:
            self._flights.pop(key, None)
            if not finished.cancelled():
                finished.exception()  # read, so a flight nobody awaits any more does not log "never retrieved"

        flight.add_done_callback(done)
        return flight

    def _start_refresh(self, key: tuple[str, int, str | None, int], ctx: RecordContext, embedding_size: int) -> None:
        flight = self._start_flight(key, ctx, embedding_size)

        async def watch() -> None:
            try:
                await flight
            except Exception as error:
                # The collection could not be checked again: the entry is no longer trusted, and the next caller checks for itself.
                self._existence.forget(key[0])
                log_failure(self._logger, "collection.refresh.failed", error, collection=key[0])

        task = spawn_in_request(watch())
        self._refreshes.add(task)
        task.add_done_callback(self._refreshes.discard)

    async def drain_refreshes(self) -> None:
        """Wait for the refreshes running behind callers (shutdown, tests)."""
        while self._refreshes:
            pending = list(self._refreshes)
            await asyncio.gather(*pending, return_exceptions=True)
            # Gathering tasks that are already done completes without yielding, so their done-callbacks (which remove them from
            # the set) have not run: drop them here and give the loop a turn, or this would spin on them for ever.
            self._refreshes.difference_update(task for task in pending if task.done())
            await asyncio.sleep(0)

    async def _ensure_collection_checked(self, ctx: RecordContext, embedding_size: int) -> str:
        name = self.resolve_write_collection(ctx)
        existing_dim = await self._existing_dimension(name)
        if existing_dim is not None:
            self._assert_dimension(name, existing_dim, embedding_size)
            if self._index_retry.failing(name):
                # Once an attempt has failed, the write does not wait for the next one: a store that timed out
                # would hold every write for its whole timeout again.
                self._retry_payload_indexes_later(name)
            else:
                await self._ensure_payload_indexes(name)
            await self._reconcile_lexical(name, existing_dim)
            # Manifest first, cache second: a record() that raises leaves the
            # name unmarked, so the retry re-enters here and records it. Marked
            # first, the retry would hit matches_dimension above and store
            # points in a collection the manifest does not list.
            await self._record_in_manifest(name, ctx, embedding_size)
            self._existence.mark(name, dimension=existing_dim, embedding_model=ctx.embedding_model)
            return name

        # Absent now, so whatever this process saw indexed was another collection of the same name.
        self._indexed.forget(name)
        await self._warn_if_over_advisory_ceiling(name)

        absent_at = self._pins().now()
        config = self._collection_config_factory(embedding_size)
        try:
            await self._vector_db_service.create_collection(
                collection_name=name, config=config
            )
            self._logger.info("Created collection '%s'", name)
            # The tier, or without one on_disk for the keyword indexes, goes only on a new collection's indexes:
            # re-sending an index with other params moves or rebuilds it, which belongs to an explicit reconcile.
            await self._ensure_payload_indexes(name, memory=config.tiers.payload_indexes, new_collection=True)
        except Exception as e:
            if "already exists" not in str(e).lower():
                self._logger.error("Error creating collection '%s': %s", name, error_text(e))
                raise VectorStoreError(
                    "Failed to create collection",
                    details={"collection": name, "error": str(e)},
                )
            self._logger.info(
                "Collection '%s' was created concurrently; verifying dimension", name
            )
            concurrent_dim = await self._existing_dimension(name)
            if concurrent_dim is not None:
                self._assert_dimension(name, concurrent_dim, embedding_size)
            await self._ensure_payload_indexes(name)
            await self._reconcile_lexical(name, embedding_size)

        # A pin left over by a crash between a drop and the pin's removal; one claimed after the
        # collection came to exist is the writer's and stays.
        await self._guard().replace_stale_for_writer(name, ctx.embedding_model, absent_at)
        # Manifest first, for the same reason as the branch above.
        await self._record_in_manifest(name, ctx, embedding_size)
        self._existence.mark(name, dimension=embedding_size, embedding_model=ctx.embedding_model)
        return name

    def _assert_dimension(self, name: str, existing: int, required: int) -> None:
        if existing == required:
            return
        raise VectorStoreError(
            f"Embedding model dimension mismatch: collection '{name}' was "
            f"created with dimension {existing} but the current model produces "
            f"dimension {required}. Re-index by deleting the collection and "
            f"re-running indexing, or switch back to the original embedding model.",
            details={
                "collection": name,
                "existing_dim": existing,
                "required_dim": required,
            },
        )

    async def _warn_if_over_advisory_ceiling(self, name: str) -> None:
        """Warn — never refuse — when a new collection crosses the provider's ceiling.

        The number is a practical guideline (shard budgets, per-index memory),
        not a hard limit, and it is reached gradually as connectors are added.
        Refusing to create the collection would fail indexing for whichever
        record happened to arrive at the boundary; a warning tells the operator
        while their data keeps flowing.
        """
        if not self._max_collections_advisory:
            return
        try:
            managed = await self._manifest_store.list()
        except Exception:
            return
        if len(managed) + 1 > self._max_collections_advisory:
            self._logger.warning(
                "Creating collection '%s' brings this deployment to %d collections, "
                "above the %d that provider '%s' recommends. Strategy '%s' is "
                "producing more collections than expected — check whether it is "
                "grouping on the axis you intended.",
                name,
                len(managed) + 1,
                self._max_collections_advisory,
                self._vector_db_service.get_service_name(),
                self.strategy_name,
            )

    async def _record_in_manifest(
        self, name: str, ctx: RecordContext, embedding_size: int
    ) -> None:
        # Strict: a read that failed is not an absent entry, which would let another model relabel the collection.
        existing = await self._manifest_store.get(name, fresh=True, raise_if_unreadable=True)
        # No entry is an index the manifest never named: judged like an entry that names no model. Recording the new
        # model would relabel vectors of the old one: the write is refused instead.
        # An entry that cannot be read but names its model counts as that model's.
        known = existing or self._manifest_store.kept().get(name)
        stored = known.embedding_model if known else None
        if not same_embedder(stored, ctx.embedding_model) and await self._holds_points(name):
            raise (EmbedderLabelMissingError if existing is not None and not stored else EmbedderMismatchError)(name)
        epochs = self._pins().epochs
        relabel = bool(stored) and not same_embedder(stored, ctx.embedding_model)
        # A token bound to another model with the manifest already naming this one: a relabel that moved the epoch and
        # never recorded (it failed or lost to this one). Every batch is refused under it, so it is replaced; the
        # tokens before it keep their points, which are of the recorded model, so nothing is retired.
        bound = None if relabel else await epochs.bound_model(name)
        rebind = bound is not None and not same_embedder(bound, ctx.embedding_model)
        # Relabelled while empty, so like a drop: a new epoch, moved before the new model is recorded, and bound to that
        # model in the same write. A batch accepted under the old epoch cannot confirm and is swept or embedded again. A
        # batch that captures the new epoch learns its model with it and is refused before it writes when it is of
        # another (check_writer_model); a token never changes its model, so a batch whose epoch is still current when
        # it is confirmed was written for the model recorded here.
        ticket = await epochs.begin_reset(name, ctx.embedding_model) if relabel or rebind else None
        entry = self._manifest_entry(name, ctx, embedding_size, ctx.embedding_model)
        if ticket is None:
            # No epoch orders this write against another writer's, so it adds the entry or replaces the one judged above.
            # One recorded since, maybe for another model, is judged like any other.
            # A stored value that names no model leaves nothing to judge, so it is replaced like an absent one.
            written = known != entry and await self._manifest_store.record(
                entry, only_if_absent=known is None, over_malformed=True, only_if_still=known
            )
            if not written and await self._manifest_store.get(name, fresh=True, raise_if_unreadable=True) != entry:
                await self._record_in_manifest(name, ctx, embedding_size)
            return
        await self._manifest_store.record(entry)
        if relabel:
            await epochs.confirm_reset(ticket)
        token, model = await epochs.current_with_model(name)
        if token == ticket.token or model is None or same_embedder(model, ctx.embedding_model):
            return
        # A relabel for another model moved the epoch after this one: whatever order the two records landed in, the
        # label is the model of the current epoch, so it is written again and this writer is refused. The write is
        # kept only if the epoch it was read from is still current afterwards: a relabel after that read records its
        # own model after it moves the epoch, so after this write; one before it is read again here.
        for _ in range(_LABEL_REPAIR_ATTEMPTS):
            await self._manifest_store.record(self._manifest_entry(name, ctx, embedding_size, model))
            now, now_model = await epochs.current_with_model(name)
            if now == token or now_model is None:  # still current, or a drop moved it (it forgets the entry itself)
                break
            token, model = now, now_model
        raise EmbedderMismatchError(name)

    def _manifest_entry(self, name: str, ctx: RecordContext, embedding_size: int, model: str | None) -> ManagedCollection:
        return ManagedCollection(
            name=name,
            collection_type=ctx.collection_type.value,
            embedding_dimension=embedding_size,
            strategy_name=self.strategy_name,
            embedding_model=model,
        )

    async def check_writer_model(self, name: str, model: str | None, fence: Fence | None = None) -> None:
        """Raise ``EmbedderMismatchError`` when the batch's epoch was bound to another model, or the manifest names
        another model for the collection. Read fresh right before each batch is written: the check in
        ``ensure_collection`` is cached, and the collection may have been relabelled for another model since."""
        if fence is not None and fence.model is not None and not same_embedder(fence.model, model):
            raise EmbedderMismatchError(name)
        existing = await self._manifest_store.get(name, fresh=True, raise_if_unreadable=True)
        existing = existing or self._manifest_store.kept().get(name)
        stored = existing.embedding_model if existing else None
        if stored and not same_embedder(stored, model):
            raise EmbedderMismatchError(name)

    async def _holds_points(self, name: str) -> bool:
        info = await self._vector_db_service.get_collection_info(name)
        return bool(info.exists and info.points_count)

    async def _existing_dimension(self, name: str) -> int | None:
        info = await self._vector_db_service.get_collection_info(name)
        return info.dense_dimension if info.exists else None

    def fence_ready(self, name: str) -> bool:
        """False while the fields a resumed embedding run filters on are not known to be indexed."""
        return name not in self._fence_missing

    def _retry_payload_indexes_later(self, name: str) -> None:
        """Try a collection's missing payload indexes again in the background, once its backoff allows.

        The write that triggers it goes on: until the fence fields are proven indexed, ``fence_ready`` stays False
        and a resumed run embeds everything again, so nothing depends on this finishing first.
        """
        if not self._index_retry.failing(name) or not self._index_retry.due(name):
            return
        running = self._index_retries.get(name)
        if running is not None and not running.done():
            return
        # Collection-level work that outlives the write that noticed the gap: no request's context goes with it.
        task = spawn_detached(self._retry_payload_indexes(name), name="vector-index-retry")
        self._index_retries[name] = task
        task.add_done_callback(lambda done: self._forget_retry(name, done))

    def _forget_retry(self, name: str, task: "asyncio.Task[None]") -> None:
        if self._index_retries.get(name) is task:
            del self._index_retries[name]

    async def _retry_payload_indexes(self, name: str) -> None:
        try:
            await self._ensure_payload_indexes(name)
        except Exception as e:
            self._index_retry.failed(name)
            log_failure(
                self._logger, "vector.payload_index_retry_failed", e,
                level=logging.WARNING, include_error_text=False, collection=name,
            )

    def _managed_indexes(self, name: str) -> tuple[tuple[str, dict], ...]:
        base = PAYLOAD_KEYWORD_INDEXES + ((*SCOPE_KEYWORD_INDEXES, *SCOPE_INTEGER_INDEXES) if scope_fields_enabled() else ())
        return base + MEMORY_PAYLOAD_INDEXES if name == self.memory_collection_name() else base

    def memory_collection_name(self) -> str:
        return sanitize_collection_name(self._strategy.fixed_collection_name(CollectionType.MEMORY))

    async def _present_indexes(self, name: str, indexes: dict[str, dict]) -> frozenset[str] | None:
        """The fields the store says are already indexed; empty when the provider cannot tell, None when the read
        failed. Raises when the store is out of reach: every create after it would wait out the same timeout."""
        try:
            present = await self._vector_db_service.existing_payload_indexes(name, indexes)
        except Exception as e:
            if store_unavailable(self._vector_db_service, e) is not None:
                raise
            log_failure(
                self._logger, "vector.payload_index_read_failed", e,
                level=logging.WARNING, include_error_text=False, collection=name,
            )
            return None
        # A provider that cannot tell answers None (a mocked one, a mock); either way every field is created.
        return frozenset(present) if isinstance(present, (set, frozenset)) else frozenset()

    async def _ensure_payload_indexes(
        self, name: str, memory: MemoryTier | None = None, *, new_collection: bool = False
    ) -> None:
        """Create the payload indexes the collection lacks.

        Only the missing ones: creating one that is there is a write on Qdrant that queues behind the optimizer.
        A failure leaves the collection to :class:`_IndexRetryBackoff`; a fence field not proven indexed also turns
        resuming off for it (``fence_ready``) until a later attempt proves it.

        One run per collection at a time. Every writer that finds the collection unobserved (a cold start, an expired
        observation, an invalidation) used to read the schema and create what it lacked on its own: hundreds of
        concurrent schema reads and, while an index was missing or failing, hundreds of CreateFieldIndex updates, each
        of which takes the collection's segment locks on Qdrant. Now the callers that arrive during a run wait for it
        and read its outcome (``fence_ready``, the backoff, the observation) instead of repeating it.
        """
        # A run joins only callers that see the collection as the run did: after a drop or recreate (the observation
        # generation moved) a caller starts its own, so it never adopts the outcome of a collection that is gone.
        generation = self._indexed.generation(name)
        pending = self._pending_placement.get(name)
        if pending is not None and pending[0] == generation:
            memory = memory if memory is not None else pending[1]
            new_collection = new_collection or pending[2]
        # Keyed with the loop too: a task is awaited only on its own loop, so each loop has its own run to join.
        loop = asyncio.get_running_loop()
        key = (name, loop)
        run = self._index_ensures.get(key)
        if run is None or run.generation != generation:
            run = _IndexEnsureRun(generation=generation, memory=memory, on_disk=new_collection)
            # Collection-level work shared by every caller: no one request's context (org, unit of work) goes with it.
            run.task = spawn_detached(self._run_payload_index_ensure(name, run), name="vector-index-ensure")
            self._index_ensures[key] = run
            run.task.add_done_callback(lambda done: self._forget_index_ensure(key, run, done))
        else:
            # The tier (or a new collection's on_disk) goes on the creates a run has yet to send: a joiner that carries
            # one must not lose it. An index the run already created keeps the store's default placement; it is not
            # sent again, since re-sending an index with other params rebuilds it.
            if run.memory is None:
                run.memory = memory
            run.on_disk = run.on_disk or new_collection
        if run.memory is not None or run.on_disk:
            self._pending_placement[name] = (generation, run.memory, run.on_disk)
        # Shielded: a caller that is cancelled (a record's timeout) leaves the run going for the others.
        await asyncio.shield(run.task)

    def _forget_index_ensure(
        self, key: tuple[str, asyncio.AbstractEventLoop], run: "_IndexEnsureRun", task: "asyncio.Task[None]"
    ) -> None:
        if self._index_ensures.get(key) is run:
            del self._index_ensures[key]
        if not task.cancelled():
            task.exception()  # read, so a run nobody awaits any more does not log "never retrieved"

    async def _run_payload_index_ensure(self, name: str, run: "_IndexEnsureRun") -> None:
        indexes = dict(self._managed_indexes(name))
        wanted = frozenset(indexes)
        if self._indexed.covers(name, wanted):
            return
        # Taken before the first await: an invalidation or a drop meanwhile means this run's outcome (success or
        # failure) is about a collection that is gone, so it records neither and the next ensure checks again.
        generation = self._indexed.generation(name)
        try:
            present = await self._present_indexes(name, indexes)
        except Exception as e:
            log_failure(
                self._logger, "vector.payload_index_failed", e,
                level=logging.WARNING, include_error_text=False, collection=name, reason="store_unavailable",
            )
            if self._indexed.generation(name) == generation:
                self._index_failed(name, fence=bool(wanted & _FENCE_FIELDS))
            return
        if present is None and run.memory is None and not run.on_disk:
            # An existing collection whose indexes could not be read: re-sending one that exists with other placement
            # moves it (Qdrant applies an on_disk-only change), so nothing is sent; the backoff tries again. A new
            # collection's creates carry its placement, so they are safe to send.
            if self._indexed.generation(name) == generation:
                self._index_failed(name, fence=bool(wanted & _FENCE_FIELDS))
            return
        done = set(present or ())
        failed = False
        for field_name, schema in indexes.items():
            if field_name in done:
                continue
            try:
                await self._vector_db_service.create_index(
                    collection_name=name,
                    field_name=field_name,
                    field_schema=_placed(schema, run),
                )
            except Exception as e:
                err = str(e).lower()
                if not ("already exists" in err or "already exist" in err or "conflict" in err or "duplicate field" in err):
                    failed = True
                    log_failure(
                        self._logger, "vector.payload_index_failed", e,
                        level=logging.WARNING, include_error_text=False, collection=name, field=field_name,
                    )
                    if store_unavailable(self._vector_db_service, e) is not None:
                        break  # every create after it would wait out the same timeout
                    continue
            done.add(field_name)
        if self._indexed.generation(name) != generation:
            return
        if failed:
            self._index_failed(name, fence=bool((wanted & _FENCE_FIELDS) - done))
            return
        self._fence_missing.discard(name)
        self._index_retry.succeeded(name)
        self._indexed.record(name, wanted)
        self._pending_placement.pop(name, None)

    def _index_failed(self, name: str, *, fence: bool) -> None:
        if fence:
            self._fence_missing.add(name)
        else:
            self._fence_missing.discard(name)
        self._index_retry.failed(name)

    async def reconcile_payload_indexes(self) -> list[str]:
        """Make sure every managed collection has the payload indexes this release filters on; never raises.

        Meant for service startup, like :meth:`reconcile_lexical_scoring`: a deployment that only serves search never reaches the
        write path that ensures them, and a collection from an older release may lack some (Redis refuses a filter on a field its
        index does not hold). Idempotent on every store. Returns the collections it went over.
        """
        try:
            managed = await self.list_managed_collections(fresh=True)
        except Exception as e:
            self._logger.warning("Could not list collections to ensure payload indexes: %s", error_text(e))
            return []
        done: list[str] = []
        for entry in managed:
            try:
                await self._ensure_payload_indexes(entry.name)
                done.append(entry.name)
            except Exception as e:
                self._logger.warning("Could not ensure payload indexes on '%s': %s", entry.name, error_text(e))
        return done

    async def reconcile_lexical_scoring(self) -> list[str]:
        """Bring every managed collection's keyword scoring up to date.

        Meant for service startup, so a deployment that is only serving search
        (no new writes reaching ``ensure_collection``) is fixed too. Returns
        the collections that changed; one that fails is logged and skipped.
        """
        managed = await self.list_managed_collections(fresh=True)
        return [
            entry.name
            for entry in managed
            if await self._reconcile_lexical(entry.name, entry.embedding_dimension)
        ]

    async def heal_unnamed_entries(
        self, embedder, model: str, *, org_ids: list[str], multimodal: bool, only: set[str] | None = None,  # noqa: ANN001
    ) -> HealReport:
        """Give an entry that names no model the configured ``model``, only when its stored vectors prove ``model``
        built them and the epoch binds no other model; never raises. ``only``: just these collections (a retry).

        Meant for service startup, beside :meth:`reconcile_payload_indexes`. A Private floor refuses every search and
        write of such an entry. The scan is bounded (``HEAL_SCAN_MAX_POINTS``, ``HEAL_SCAN_MAX_SECONDS``): a collection
        that reaches the bound is left to the repair command, which scans all of it. A read that fails skips the entry
        (``HealReport.skipped``, the caller may try again): it decides nothing.

        A refused entry is probed again at the next start, not remembered as refused: a stored verdict could go stale
        (another model configured, the collection written since) and would then keep search refused with nothing to
        lift it, and while it stays refused on a Private install search is down, which one WARNING per start reports.
        """
        report = HealReport()
        try:
            managed = await self._manifest_store.list(fresh=True, raise_if_unreadable=True)
        except Exception as e:
            log_failure(self._logger, "vector.manifest_heal.skipped", e, include_error_text=False)
            report.unreadable = True
            return report
        for entry in managed:
            if not lost_label(entry) or (only is not None and entry.name not in only):
                continue
            try:
                found = await self.assess_unnamed_entry(
                    entry.name, embedder, model, org_ids=org_ids, multimodal=multimodal,
                    max_scan=HEAL_SCAN_MAX_POINTS, max_scan_seconds=HEAL_SCAN_MAX_SECONDS,
                )
                probe = found.probe
                if probe is None or (org_ids and probe.scanned == 0):
                    log_event(self._logger, "vector.manifest_heal.empty", level=logging.DEBUG, collection=entry.name)
                    continue
                reason = _heal_refusal(found, org_ids) or await self.restore_model(entry, model)
            except Exception as e:
                log_failure(self._logger, "vector.manifest_heal.skipped", e, include_error_text=False, collection=entry.name)
                report.skipped.append(entry.name)
                continue
            if reason is not None:
                log_event(
                    self._logger, "vector.manifest_heal.refused", level=logging.WARNING,
                    collection=entry.name, model=model, verdict=probe.verdict.value, reason=reason,
                    sampled=probe.sampled, median=probe.median, p5=probe.p5, minimum=probe.minimum,
                    scanned=probe.scanned, epoch_model=found.epoch_model, repair_command=REPAIR_COMMAND,
                    # A bounded scan saw the points a store pages first: on pgvector the oldest, elsewhere a range of ids.
                    scanned_first=(
                        ("oldest points" if self._vector_db_service.get_service_name() == "pgvector" else "lowest point ids")
                        if probe.scan_capped else None
                    ),
                )
                continue
            log_event(
                self._logger, "vector.manifest_heal.healed",
                collection=entry.name, model=model, sampled=probe.sampled, median=probe.median, p5=probe.p5,
                minimum=probe.minimum,
            )
            report.healed.append(entry.name)
        return report

    async def assess_unnamed_entry(
        self, name: str, embedder, model: str, *, org_ids: list[str], multimodal: bool,  # noqa: ANN001
        max_scan: int | None = None, max_scan_seconds: float | None = None,
    ) -> UnnamedAssessment:
        """Probe ``name``'s stored vectors with ``embedder`` (of ``model``) and read the model its epoch is bound to.
        A failed read raises."""
        epoch_model = await self._pins().epochs.bound_model(name)
        conflict = bool(epoch_model) and not same_embedder(epoch_model, model)
        if not await self._vector_db_service.collection_exists(name):
            return UnnamedAssessment(None, epoch_model, conflict)
        probe = await probe_collection(
            self._vector_db_service, name, embedder, org_ids=org_ids, multimodal=multimodal,
            max_scan=max_scan, max_scan_seconds=max_scan_seconds,
        )
        return UnnamedAssessment(probe, epoch_model, conflict)

    async def restore_model(self, entry: ManagedCollection, model: str, *, check_epoch: bool = True) -> str | None:
        """Name ``model`` on ``entry`` while the stored entry is still exactly ``entry``; None once written, else why not.

        The epoch is read again here, not only before the scan (which can take minutes): a relabel for another model
        moves it before it records its model. The write itself is conditional on the entry (``record(only_if_still=)``),
        so a model another writer recorded since is never replaced."""
        if check_epoch:
            bound = await self._pins().epochs.bound_model(entry.name)
            if bound and not same_embedder(bound, model):
                return "epoch_binds_another_model"
        # Its own entry only (``repair=False``): naming one model is no reason to drop what the read could not use.
        if await self._manifest_store.record(replace(entry, embedding_model=model), only_if_still=entry, repair=False):
            return None
        # Not written: another replica may have restored the same label first, which is a heal, not a refusal.
        now = await self._manifest_store.get(entry.name, fresh=True, raise_if_unreadable=True)
        if now is not None and now.embedding_model and same_embedder(now.embedding_model, model):
            return None
        return "entry_changed"

    async def _reconcile_lexical(self, name: str, dimension: int) -> bool:
        """Reconcile one collection at most once per process; never raises.

        A collection that cannot be checked keeps serving with the scoring it
        has, and is retried the next time it is seen.
        """
        if name in self._lexically_reconciled:
            return False
        try:
            changed = await self._vector_db_service.reconcile_lexical_scoring(
                collection_name=name, config=self.build_collection_config(dimension)
            )
        except Exception as e:
            self._logger.warning(
                "Could not reconcile keyword scoring on '%s': %s", name, error_text(e)
            )
            return False
        self._lexically_reconciled.add(name)
        return changed is not None

    def invalidate(self, name: str) -> None:
        """Force the next resolution for ``name`` to re-check the vector DB.

        Call this after a "collection not found" error surfaces from a data
        operation — the cache would otherwise keep assuming the collection
        exists until its TTL expires, failing every write in between.
        """
        self._existence.invalidate(name)
        self._indexed.forget(name)

    # ------------------------------------------------------------------
    # Read-path resolution
    # ------------------------------------------------------------------

    async def resolve_for_query(self, ctx: QueryContext) -> list[str]:
        """Resolve read collections, filtered to ones that actually exist.

        A non-existent collection is silently skipped rather than erroring — a
        strategy can legitimately name a collection before anything has been
        indexed into it. One the store could not be asked about is kept: the
        search that follows reports a store that is down, where leaving the
        collection out would read as "nothing found".
        """
        # Strict: a failed read is not a manifest that names no model, which a Private floor reads as the default model.
        managed = await self._manifest_store.list(raise_if_unreadable=True)
        # An unreadable entry that names its model is still a collection to search, and to compare models with.
        managed += self._manifest_store.kept().values()
        if ctx.collection_type in FIXED_NAME_TYPES:
            candidates = [sanitize_collection_name(self._strategy.fixed_collection_name(ctx.collection_type))]
        else:
            candidates = [
                sanitize_collection_name(name)
                for name in self._strategy.resolve_read_collections(ctx, managed)
            ]
        models = {entry.name: entry.embedding_model for entry in managed}
        for name in candidates:
            stored = models.get(name)
            # An index that names no model is judged only once it holds vectors: before the first write there is
            # nothing to mismatch, and the search answers "nothing indexed yet".
            if not same_embedder(stored, ctx.embedding_model) and (stored or await self._holds_points_for_read(name)):
                # Scores against another model's vectors mean nothing: an explicit error, never an empty result.
                raise (EmbedderLabelMissingError if name in models and not stored else EmbedderMismatchError)(name)
        found = await asyncio.gather(*(self._may_exist(name) for name in candidates))
        return [name for name, there in zip(candidates, found, strict=True) if there]

    async def _holds_points_for_read(self, name: str) -> bool:
        try:
            return await asyncio.wait_for(self._holds_points(name), timeout=_READ_CHECK_SECONDS)
        except Exception as e:
            kind = classify_search_error(self._vector_db_service, e)
            if kind is None:
                raise
            raise VectorSearchUnavailableError(kind, name) from e

    async def _may_exist(self, name: str) -> bool:
        """False only when the store says the collection is not there."""
        if self._existence.is_fresh(name):
            return True
        try:
            there = await asyncio.wait_for(self._vector_db_service.collection_exists(name), timeout=_READ_CHECK_SECONDS)
        except Exception as e:
            self._logger.warning(
                "Could not check existence of collection %s: %s", name, error_text(e)
            )
            return True
        if there:
            self._existence.mark(name)
        return there

    # ------------------------------------------------------------------
    # Delete-path resolution (execution stays in IndexingPipeline, which
    # holds the graph provider needed for the safe per-VRID delete dance)
    # ------------------------------------------------------------------

    async def resolve_delete_scope(self, ctx: DeleteContext) -> DeleteScope:
        """Resolve how this connector's data should be removed.

        Establishes ``is_last_writer_to_collection`` before asking the
        strategy, because that is the fact a strategy needs to choose
        ``DROP_COLLECTION`` over ``FILTERED_DELETE`` and the one thing it may
        not compute itself (it would need graph I/O, which strategies are
        deliberately barred from). Without a ``liveness_probe`` the flag stays
        ``None`` — "unproven", never "safe" — and a ``DROP_COLLECTION`` asked
        for on an unproven flag is downgraded here rather than at the point of
        execution, so no caller can route around the check.
        """
        resolved_ctx = await self._with_liveness(ctx)
        scope = self._strategy.resolve_delete_scope(resolved_ctx)
        action = scope.action
        filter_field = scope.filter_field
        filter_values = scope.filter_values
        if (
            action == DeleteAction.DROP_COLLECTION
            and resolved_ctx.is_last_writer_to_collection is not True
        ):
            self._logger.warning(
                "Strategy '%s' asked to drop %s for connector %s, but this "
                "deployment cannot prove no other connector writes there; "
                "downgrading to a filtered delete.",
                self.strategy_name,
                scope.collection_names,
                ctx.connector_id,
            )
            action = DeleteAction.FILTERED_DELETE
            # A drop scope carries no filter, so supply the membership field
            # every point already carries before handing it to the executor.
            filter_field = filter_field or CONNECTOR_IDS_FIELD
            if not filter_values:
                filter_values = [ctx.connector_id] if ctx.connector_id else None
        return DeleteScope(
            action=action,
            collection_names=[
                sanitize_collection_name(n) for n in scope.collection_names
            ],
            filter_field=filter_field,
            filter_values=filter_values,
        )

    async def _with_liveness(self, ctx: DeleteContext) -> DeleteContext:
        if self._liveness_probe is None or ctx.is_last_writer_to_collection is not None:
            return ctx
        target = self.resolve_write_collection(
            RecordContext(
                org_id=ctx.org_id,
                collection_type=ctx.collection_type,
                connector_id=ctx.connector_id,
                connector_name=ctx.connector_name,
            )
        )
        try:
            is_last = await self._liveness_probe(ctx, target)
        except Exception as e:
            # An unproven flag costs a filtered delete; a wrongly-true one
            # drops a collection another connector still writes to.
            self._logger.warning(
                "Liveness probe failed for connector %s on %s: %s",
                ctx.connector_id,
                target,
                error_text(e),
            )
            return ctx
        return replace(ctx, is_last_writer_to_collection=is_last)

    def _pins(self) -> CollectionPinStore:
        # The pin lives in the same configuration store as the manifest, and the registry has no other use for it.
        return CollectionPinStore(self._manifest_store.config_service, self._logger)

    def _guard(self) -> PrecisionGuard:
        return PrecisionGuard(self._pins(), self._vector_db_service, self._logger)

    async def replace_stale_org_pin(self, org: str, model: str | None, observed_at: float) -> list[str]:
        """After a store with one space per org replaced an org's empty space: replace that org's stale pins.

        Only this event, never an empty space on its own: an empty space is not re-pinned on a count.
        """
        replaced: list[str] = []
        for entry in await self.list_managed_collections():
            did = await self._guard().replace_stale_for_writer(entry.name, entry.embedding_model or model, observed_at, org)
            if did:
                replaced.append(entry.name)
        return replaced

    async def release_orphan_pins(self) -> list[str]:
        """Release the pins of collections that no longer exist; a pin over a collection that is there stays."""
        return await self._pins().release_orphans(self._vector_db_service.collection_exists)

    async def sweep_dead_epochs(self, org_ids: list[str]) -> None:
        """Delete, from every managed collection, the points written under retired epochs, for each of *org_ids* (the cleanup's tail).

        Every store deletes for one organisation, so the sweep runs once per organisation, each under its own
        scope. A sweep that cannot run is repeated at the end of the next record of that organisation.
        """
        for entry in await self.list_managed_collections(fresh=True):
            for org in org_ids:
                with for_org(org, job="epoch_sweep"):
                    await self._guard().sweep_dead(entry.name, org)

    async def delete_collection(self, name: str) -> None:
        """Idempotent drop: a missing collection is treated as success."""
        await self._drop(name)
        await self._manifest_store.forget(name)

    async def _drop(self, name: str) -> None:
        # A new epoch is current before anything is dropped, so a batch that was embedded for the old index can
        # no longer claim a pin or confirm a write; the old one is retired only once the drop is confirmed.
        # A bump that cannot be written stops the drop here.
        ticket = await self._pins().epochs.begin_reset(name)
        self._indexed.forget(name)
        try:
            await self._vector_db_service.delete_collection(name)
        except Exception as e:
            if not _is_collection_missing(e):
                raise
            self._logger.info("Collection %s already absent", name)
        # Again once it is gone: an ensure that ran during the delete read the old collection's indexes and may have
        # recorded them; the replacement must be checked, and any ensure still in flight records nothing.
        self._indexed.forget(name)
        # A second epoch after the delete returned: a batch that was accepted under the first one while the delete was running
        # (it wrote into the collection being dropped) can no longer confirm. Retried like the first; if it cannot be made, the first
        # reset is still confirmed (the drop did happen) and the error is raised, so the cleanup fails visibly and can be run
        # again; the collection is absent until then and is created by the next writer.
        epochs = self._pins().epochs
        try:
            for attempt in range(_SECOND_RESET_ATTEMPTS):
                try:
                    ticket = await epochs.begin_reset(name)
                    break
                except Exception:
                    if attempt == _SECOND_RESET_ATTEMPTS - 1:
                        raise
                    await asyncio.sleep(_SECOND_RESET_WAITS[min(attempt, len(_SECOND_RESET_WAITS) - 1)])
        except Exception:
            self._logger.error(
                "Collection %s was dropped but its epoch could not be moved again; writers that began during the drop are not fenced. "
                "Run the cleanup again", name,
            )
            await epochs.confirm_reset(ticket)
            self._existence.invalidate(name)
            raise
        await epochs.confirm_reset(ticket)
        self._existence.invalidate(name)
        # After the vectors, never before: a crash in between leaves a pin over nothing, which the next
        # creator of the collection replaces; the other order would leave vectors with no pin. A pin the
        # store cannot confirm gone fails the drop, so the cleanup fails visibly and can be run again.
        await self._pins().release_collection(name)

    # ------------------------------------------------------------------
    # Model-change rebuild
    # ------------------------------------------------------------------

    async def drop_memory_collections(self) -> list[str]:
        """Drop every memory collection: a projection of memory's own rows. Its epoch moves, so every partition reads as
        rebuilding until the memory reconciler has refilled it; the projector's next write creates it for the model it embeds with.
        Run on every embedding change, records or not (memory may be the only collection an install holds)."""
        dropped: list[str] = []
        entries = [
            entry
            for entry in await self.list_managed_collections(fresh=True, strict=True)
            if entry.collection_type == CollectionType.MEMORY.value
        ]
        # The type has one collection. An entry that gives the type to another name is wrong, and nothing would refill what it names.
        if any(entry.name != self.memory_collection_name() for entry in entries):
            raise ValueError("a manifest entry of the memory type must name the memory collection")
        for entry in entries:
            await self.delete_collection(entry.name)
            self._logger.info("Dropped memory collection %s for the memory reconciler to refill", entry.name)
            dropped.append(entry.name)
        return dropped

    async def check_records_rebuild(self, records_dimension: int | None) -> None:
        """Raise what ``recreate_records_collections`` would meet before its first drop: a manifest that cannot be read,
        a dimension nobody knows, a vector store that does not answer. Changes nothing."""
        for entry in await self._rebuildable(records_dimension):
            await self._vector_db_service.get_collection_info(entry.name)

    async def _rebuildable(self, records_dimension: int | None) -> list[ManagedCollection]:
        """Every managed collection, read strictly; raises when a records one has no dimension to be recreated at."""
        managed = await self.list_managed_collections(fresh=True, strict=True)
        unknown = [
            entry.name for entry in managed
            if entry.collection_type == CollectionType.RECORDS.value and not (records_dimension or entry.embedding_dimension)
        ]
        if unknown:
            raise VectorStoreError(
                "The embedding model does not answer and the vector size of its collection is not recorded; nothing was dropped",
                details={"collections": unknown},
            )
        return managed

    async def recreate_records_collections(
        self,
        records_dimension: int | None,
        *,
        current_strategy: str | None = None,
        embedding_model: str | None = None,
    ) -> list[str]:
        """Drop and recreate every managed records collection, empty.

        Used by the ``deleteVectorCollection`` rebuild flow and by an
        embedding-model change. Recreates each collection under its existing
        name — already resolved by the strategy that created it — rather than
        re-resolving, so a rebuild triggered mid strategy-change still targets
        the collections that actually hold data.

        Only ``CollectionType.RECORDS`` entries are touched, including on a
        deployment whose manifest lists the entity index because an earlier
        release adopted it. That collection is a projection of the graph owned
        by ``EntityVectorStore``, which recreates it for a new model and
        refills it; dropped here it stayed empty, since the rebuild that fills
        it had every pass recorded as done.

        The manifest is read strictly. A store that cannot be read answers
        like an empty manifest, and both callers act on "nothing to rebuild"
        as success: the cleanup has by then reset every record for
        re-indexing into a collection that still holds the old vectors.

        The drop deliberately does not go through ``delete_collection``: that
        forgets the manifest entry, and a create failing straight afterwards
        would leave the collection gone *and* unmanaged — invisible to the
        model-change guard and to the next rebuild, with nothing left to find
        it by.

        With ``current_strategy`` (the rebuild, which is how a strategy change
        is carried out), a records collection written by another strategy is
        dropped and forgotten instead: nothing resolves to it any more, and
        recreating it would keep an empty collection forever. The current
        strategy's collections are created by the writers on first use.

        ``embedding_model`` is the model the rebuilt collections are for, recorded on each of them: the outgoing
        model would refuse every search and write of the new one. None records no model, which the first write names.

        ``records_dimension`` None (the model does not answer) recreates each collection at the dimension recorded for it.
        Empty, it holds up no model change: picking one of another dimension recreates it.
        """
        self._resolved_dimensions = {}
        managed = await self._rebuildable(records_dimension)
        await self.drop_memory_collections()
        recreated: list[str] = []
        for entry in managed:
            if entry.collection_type != CollectionType.RECORDS.value:
                self._logger.info(
                    "Leaving collection '%s' (%s) as it is: only records "
                    "collections are rebuilt here",
                    entry.name,
                    entry.collection_type,
                )
                continue
            if current_strategy and entry.strategy_name and entry.strategy_name != current_strategy:
                await self.delete_collection(entry.name)
                self._logger.info(
                    "Dropped collection %s of retired strategy %s",
                    entry.name,
                    entry.strategy_name,
                )
                continue
            dimension = records_dimension or entry.embedding_dimension
            await self._drop(entry.name)
            absent_at = self._pins().now()
            config = self._collection_config_factory(dimension)
            await self._vector_db_service.create_collection(collection_name=entry.name, config=config)
            # Placed like any new collection's indexes (see ensure_collection).
            await self._ensure_payload_indexes(entry.name, memory=config.tiers.payload_indexes, new_collection=True)
            await self._guard().replace_stale_for_writer(entry.name, entry.embedding_model, absent_at)
            await self._manifest_store.record(
                ManagedCollection(
                    name=entry.name,
                    collection_type=entry.collection_type,
                    embedding_dimension=dimension,
                    strategy_name=self.strategy_name,
                    embedding_model=embedding_model,
                )
            )
            # Marked only once the manifest holds it, as in ensure_collection.
            self._existence.mark(entry.name, dimension=dimension, embedding_model=embedding_model)
            recreated.append(entry.name)
        self._resolved_dimensions = {}
        return recreated


def _is_collection_missing(error: Exception) -> bool:
    err = str(error).lower()
    return any(
        token in err
        for token in (
            "not found",
            "not exist",
            "doesn't exist",
            "does not exist",
            "unknown collection",
            "404",
        )
    )
