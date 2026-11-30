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
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

from app.core.org_context import for_org, spawn_in_request
from app.exceptions.indexing_exceptions import VectorStoreError
from app.services.permissions.mode import scope_fields_enabled
from app.services.vector_db.collection_manifest import (
    CollectionManifestStore,
    ManagedCollection,
)
from app.services.vector_db.collection_pin import CollectionPinStore
from app.services.vector_db.collections import CollectionType, sanitize_collection_name
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    CONTENT_REV_FIELD,
    EMBED_KEY_FIELD,
    PAYLOAD_KEYWORD_INDEXES,
    SCOPE_INTEGER_INDEXES,
    SCOPE_KEYWORD_INDEXES,
)
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.models import CollectionConfig
from app.services.vector_db.precision_guard import PrecisionGuard
from app.services.vector_db.strategy import (
    CollectionStrategy,
    DeleteAction,
    DeleteContext,
    DeleteScope,
    QueryContext,
    RecordContext,
    resolve_write_collection_name,
)
from app.utils import error_class

_EXISTENCE_CACHE_TTL_SECONDS = 60

# Signature of the optional probe that answers "is this connector the last one
# writing to `collection_name`?". Only a multi-collection strategy needs the
# answer; see CollectionRegistry.resolve_delete_scope.
LivenessProbe = Callable[[DeleteContext, str], Awaitable[bool]]


_FLIGHT_GENERATION_RETRIES = 3
_SECOND_RESET_ATTEMPTS = 3
_SECOND_RESET_WAITS = (0.2, 1.0)
_FENCE_FIELDS = frozenset({CONTENT_REV_FIELD, EMBED_KEY_FIELD})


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


class _ExistenceCache:
    """Short-TTL memo of "this collection exists (at this width)"."""

    def __init__(self, ttl_seconds: float = _EXISTENCE_CACHE_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._entries: dict[str, _ExistenceEntry] = {}
        self.generation = 0

    def is_fresh(self, name: str) -> bool:
        return self._fresh(name) is not None

    def matches_dimension(self, name: str, dimension: int) -> bool:
        """True only when the cache also proves the width still matches.

        An entry written by the read path (dimension ``None``) deliberately
        does not satisfy this: the write path must re-verify, or an embedding
        model swapped mid-process would upsert the new width into the old
        collection for up to a full TTL.
        """
        entry = self._fresh(name)
        return entry is not None and entry.dimension == dimension

    def stale_matches_dimension(self, name: str, dimension: int) -> bool:
        """True when an entry past its TTL still records this width (what a refresh in flight may be served from)."""
        entry = self._entries.get(name)
        return entry is not None and entry.dimension == dimension

    def mark(self, name: str, dimension: int | None = None) -> None:
        self._entries[name] = _ExistenceEntry(
            checked_at=time.monotonic(), dimension=dimension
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
        self._liveness_probe = liveness_probe
        # Just the number, not the whole capabilities object: the registry has
        # no other reason to know what the provider supports.
        self._max_collections_advisory = max_collections_advisory
        self._existence = _ExistenceCache()
        # One slow-path run per collection and width at a time (see ensure_collection), and the refreshes kept running behind
        # the callers that were served from an expired entry.
        self._flights: dict[tuple[str, int, str | None, int], asyncio.Future[str]] = {}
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

    async def list_managed_collections(
        self, *, fresh: bool = False, strict: bool = False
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
        """
        # strict reaches the manifest read too, not only the adoption probe:
        # the manifest lives in the KV store, whose reads answer a failure as
        # "empty", so an unreadable store would otherwise reach callers as a
        # deployment with nothing in it.
        managed = await self._manifest_store.list(fresh=fresh, strict=strict)
        if managed:
            return managed
        try:
            await self._adopt_untracked_collections()
        except Exception as e:
            if strict:
                raise
            # Enumeration must not become a hard dependency on vector DB
            # reachability; callers degrade to "nothing managed".
            self._logger.warning("Could not probe for untracked collections: %s", e)
        return await self._manifest_store.list(fresh=True, strict=strict)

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
        await self._manifest_store.record(
            ManagedCollection(
                name=name,
                collection_type=collection_type.value,
                embedding_dimension=dimension,
                strategy_name=self.strategy_name,
            )
        )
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
        if self._existence.matches_dimension(name, embedding_size):
            if name in self._fence_missing:
                await self._ensure_payload_indexes(name, only=_FENCE_FIELDS)
            return name
        for _ in range(_FLIGHT_GENERATION_RETRIES):
            generation = self._existence.generation
            # A flight is shared only within one generation: a drop or recreate (invalidate) ends it for newcomers.
            key = (name, embedding_size, ctx.embedding_model, generation)
            flight = self._flights.get(key)
            if self._existence.stale_matches_dimension(name, embedding_size):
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
                error_class.log_failure(self._logger, "collection.refresh.failed", error, collection=key[0])

        task = spawn_in_request(watch())
        self._refreshes.add(task)
        task.add_done_callback(self._refreshes.discard)

    async def drain_refreshes(self) -> None:
        """Wait for the refreshes running behind callers (shutdown, tests)."""
        while self._refreshes:
            await asyncio.gather(*list(self._refreshes), return_exceptions=True)

    async def _ensure_collection_checked(self, ctx: RecordContext, embedding_size: int) -> str:
        name = self.resolve_write_collection(ctx)
        existing_dim = await self._existing_dimension(name)
        if existing_dim is not None:
            self._assert_dimension(name, existing_dim, embedding_size)
            await self._ensure_payload_indexes(name)
            await self._reconcile_lexical(name, existing_dim)
            # Manifest first, cache second: a record() that raises leaves the
            # name unmarked, so the retry re-enters here and records it. Marked
            # first, the retry would hit matches_dimension above and store
            # points in a collection the manifest does not list.
            await self._record_in_manifest(name, ctx, embedding_size)
            self._existence.mark(name, dimension=existing_dim)
            return name

        await self._warn_if_over_advisory_ceiling(name)

        absent_at = self._pins().now()
        config = self._collection_config_factory(embedding_size)
        try:
            await self._vector_db_service.create_collection(
                collection_name=name, config=config
            )
            self._logger.info("Created collection '%s'", name)
            await self._ensure_payload_indexes(name)
        except Exception as e:
            if "already exists" not in str(e).lower():
                self._logger.error("Error creating collection '%s': %s", name, e)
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
        self._existence.mark(name, dimension=embedding_size)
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
        await self._manifest_store.record(
            ManagedCollection(
                name=name,
                collection_type=ctx.collection_type.value,
                embedding_dimension=embedding_size,
                strategy_name=self.strategy_name,
                embedding_model=ctx.embedding_model,
            )
        )

    async def _existing_dimension(self, name: str) -> int | None:
        info = await self._vector_db_service.get_collection_info(name)
        return info.dense_dimension if info.exists else None

    def fence_ready(self, name: str) -> bool:
        """False while the fields a resumed embedding run filters on are not known to be indexed."""
        return name not in self._fence_missing

    async def _ensure_payload_indexes(self, name: str, only: frozenset[str] | None = None) -> None:
        indexes = PAYLOAD_KEYWORD_INDEXES + ((*SCOPE_KEYWORD_INDEXES, *SCOPE_INTEGER_INDEXES) if scope_fields_enabled() else ())
        fence_failed = False
        for field_name, schema in indexes:
            if only is not None and field_name not in only:
                continue
            try:
                await self._vector_db_service.create_index(
                    collection_name=name, field_name=field_name, field_schema=schema
                )
            except Exception as e:
                err = str(e).lower()
                if "already exists" in err or "already exist" in err or "conflict" in err or "duplicate field" in err:
                    continue
                fence_failed = fence_failed or field_name in _FENCE_FIELDS
                self._logger.warning(
                    "Failed to create payload index %s on %s: %s", field_name, name, e
                )
        if fence_failed:
            self._fence_missing.add(name)
        else:
            self._fence_missing.discard(name)

    async def reconcile_payload_indexes(self) -> list[str]:
        """Make sure every managed collection has the payload indexes this release filters on; never raises.

        Meant for service startup, like :meth:`reconcile_lexical_scoring`: a deployment that only serves search never reaches the
        write path that ensures them, and a collection from an older release may lack some (Redis refuses a filter on a field its
        index does not hold). Idempotent on every store. Returns the collections it went over.
        """
        try:
            managed = await self.list_managed_collections(fresh=True)
        except Exception as e:
            self._logger.warning("Could not list collections to ensure payload indexes: %s", e)
            return []
        done: list[str] = []
        for entry in managed:
            try:
                await self._ensure_payload_indexes(entry.name)
                done.append(entry.name)
            except Exception as e:
                self._logger.warning("Could not ensure payload indexes on '%s': %s", entry.name, e)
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
                "Could not reconcile keyword scoring on '%s': %s", name, e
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

    # ------------------------------------------------------------------
    # Read-path resolution
    # ------------------------------------------------------------------

    async def resolve_for_query(self, ctx: QueryContext) -> list[str]:
        """Resolve read collections, filtered to ones that actually exist.

        A non-existent collection is silently skipped rather than erroring — a
        strategy can legitimately name a collection before anything has been
        indexed into it.
        """
        managed = await self._manifest_store.list()
        candidates = [
            sanitize_collection_name(name)
            for name in self._strategy.resolve_read_collections(ctx, managed)
        ]
        existing: list[str] = []
        for name in candidates:
            if self._existence.is_fresh(name):
                existing.append(name)
                continue
            try:
                if await self._vector_db_service.collection_exists(name):
                    self._existence.mark(name)
                    existing.append(name)
            except Exception as e:
                self._logger.warning(
                    "Could not check existence of collection %s: %s", name, e
                )
        return existing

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
                e,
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
        try:
            await self._vector_db_service.delete_collection(name)
        except Exception as e:
            if not _is_collection_missing(e):
                raise
            self._logger.info("Collection %s already absent", name)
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

    async def recreate_records_collections(self, records_dimension: int) -> list[str]:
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
        """
        managed = await self.list_managed_collections(fresh=True, strict=True)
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
            await self._drop(entry.name)
            absent_at = self._pins().now()
            await self._vector_db_service.create_collection(
                collection_name=entry.name,
                config=self._collection_config_factory(records_dimension),
            )
            await self._ensure_payload_indexes(entry.name)
            await self._guard().replace_stale_for_writer(entry.name, entry.embedding_model, absent_at)
            await self._manifest_store.record(
                ManagedCollection(
                    name=entry.name,
                    collection_type=entry.collection_type,
                    embedding_dimension=records_dimension,
                    strategy_name=self.strategy_name,
                    embedding_model=entry.embedding_model,
                )
            )
            # Marked only once the manifest holds it, as in ensure_collection.
            self._existence.mark(entry.name, dimension=records_dimension)
            recreated.append(entry.name)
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
