"""PostgreSQL + pgvector provider: lifecycle, catalog, collections, writes, reads and dense search.

Every statement runs in a unit of work of the shared database runtime (``app.core.db``): the org is set per transaction and row-level
security does the rest. Carried so far: the lifecycle (connect, health, capabilities), the collection catalog, the per-org space
questions, the writes (upsert, delete, payload and membership), the reads (scroll, retrieve) and the dense and lexical legs of a search, fused by reciprocal rank.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
import uuid
import weakref
from typing import TYPE_CHECKING

import asyncpg

from app.config.constants.service import config_node_constants
from app.core import org_context
from app.core.db import CapabilityError, DbConfigError, DbError, WritesRefused
from app.core.db.shared import acquire_db, release_db
from app.modules.retrieval import degraded_notice
from app.services.permissions.scope_fields import (
    SCOPE_FIELDS_VERSION,
    current_scope_generation,
)
from app.services.vector_db.errors import SparseLegUnavailable
from app.services.vector_db.filters import (
    build_filter_expression,
    build_generic_conditions,
)
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.models import (
    BinaryEncoding,
    BinaryQueryEncoding,
    CollectionConfig,
    FilterExpression,
    FilterMode,
    FilterValue,
    FusionMethod,
    HealthStatus,
    HybridSearchRequest,
    QuantizationType,
    ScoreSemantics,
    ScrollResult,
    SearchFailureKind,
    SearchResult,
    VectorCollectionInfo,
    VectorDBCapabilities,
    VectorDBHealth,
    VectorPoint,
    WireCosts,
)
from app.services.vector_db.pgvector import (
    dense,
    fusion,
    lexical,
    reads,
    validate,
    writes,
)
from app.services.vector_db.pgvector.catalog import Catalog, CollectionRow, OrgSpace
from app.services.vector_db.pgvector.config import PgVectorConfig
from app.services.vector_db.pgvector.errors import (
    CollectionAlreadyExistsError,
    OrgMismatch,
    OrgRequired,
    PgVectorError,
    PgVectorUnsupportedError,
    SearchBusy,
    SpaceMismatch,
    classify_pg_search_error,
)
from app.services.vector_db.pgvector.placement import OwnLeafPolicy, PlacementPolicy
from app.services.vector_db.pgvector.probe import PgCapabilities, evaluate
from app.services.vector_db.pgvector.record_index import PgRecordIndexWriter
from app.services.vector_db.pgvector.sampler import Sample, Sampler
from app.services.vector_db.pgvector.scope import (
    ambient_or_required,
    ambient_org,
    current_statement_timeout_ms,
    org_scope,
    require_org,
)
from app.services.vector_db.pgvector.sql_filters import compile_filter, single_org
from app.services.vector_db.pgvector.visibility import Scope, scope_of
from app.services.vector_db.storage_layout import refuse_unsupported
from app.utils.error_class import error_text
from app.utils.logger import create_logger
from app.utils.logging_fields import log_once

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from datetime import datetime

    from app.config.configuration_service import ConfigurationService
    from app.core.db import KernelDB, Tx

logger = create_logger("pgvector_service")
# A claim refused for good on this connection: read-only transaction, insufficient privilege. Anything else is retried.
_WRITE_REFUSED = frozenset({"25006", "42501"})

_CAPABILITIES = VectorDBCapabilities(
    supports_sparse_vectors=True,
    supports_server_side_text_search=False,
    supported_fusion_methods=[FusionMethod.RRF],
    supports_multi_collection=True,
    score_semantics=ScoreSemantics.RANK_FUSED,
    stamps_in_catalog=True,
    spaces_per_org=True,
)
MAX_SEARCH_LIMIT = 1000   # results one request asks for at most; a leg is twice that many rows, as the prefetch of the other providers
_MAX_LEG = 2 * MAX_SEARCH_LIMIT
EXACT_SEARCH_MAX_POINTS = 100_000
MAX_SCROLL_LIMIT = 10_000   # rows one scroll page returns at most: the ceiling the other backends have (OpenSearch caps a page at 10,000)
# The legs of a search run together, a pooled connection each. Per database and event loop (each loop has its own pool, and providers built
# per call share one database), at most pool_max // 2 searches run their legs at once: the others wait here, before their budgets start,
# instead of running out of time waiting for a connection inside them (which answered busy or degraded under load).
_LEG_GATES: weakref.WeakKeyDictionary[KernelDB, weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]] = weakref.WeakKeyDictionary()


def _leg_gate(db: KernelDB) -> asyncio.Semaphore:
    loops = _LEG_GATES.setdefault(db, weakref.WeakKeyDictionary())
    loop = asyncio.get_running_loop()
    if (gate := loops.get(loop)) is None:
        gate = loops[loop] = asyncio.Semaphore(max(1, db.cfg.pool_max // 2))
    return gate


UNKNOWN_MODEL = "unknown"      # the model name of a space adopted from points that do not name theirs



def _ids(point_ids: list[str]) -> list[uuid.UUID]:
    out = []
    for i in point_ids:
        try:
            out.append(uuid.UUID(str(i)))
        except ValueError:
            continue          # an id that is no UUID names no point
    return out


def _match(spaces: list[OrgSpace], dim: int, model: str | None) -> OrgSpace | None:
    """The space vectors of ``dim`` (from ``model``, when named) belong in: the model's own space, else one adopted without a name
    (a nameless space takes any model of its dimension until a stamped write names it, see ``_claim_name``); with no model, the active
    space."""
    fits = [s for s in spaces if s.role in ("active", "shadow") and s.dim == dim]
    if model:
        return next((s for s in fits if s.effective_model == model), None) or next((s for s in fits if s.effective_model == UNKNOWN_MODEL), None)
    return next((s for s in fits if s.role == "active"), None)


def _filter_org(expr: FilterExpression) -> str:
    return require_org(single_org(expr))


def _pgvector_quantization_ok(config: CollectionConfig) -> bool:
    return (
        config.quantization == QuantizationType.BINARY
        and config.binary_encoding in (None, BinaryEncoding.ONE_BIT)
        and config.binary_query_encoding in (None, BinaryQueryEncoding.DEFAULT, BinaryQueryEncoding.BINARY)
    )


class PgVectorService(IVectorDBService):
    supports_scope_filter = True

    def __init__(self, config: ConfigurationService | PgVectorConfig) -> None:
        self.config_service = config
        self._cfg: PgVectorConfig | None = None
        self._db: KernelDB | None = None
        self._catalog: Catalog | None = None
        self.pg_capabilities: PgCapabilities | None = None
        self.placement: PlacementPolicy | None = None     # None: no policy (rows stay in the shared tree); see PgVectorConfig.placement
        self._sizer: dense.Sizer | None = None
        self._sampler: Sampler | None = None
        self._bq: dict[tuple[str, int], bool] = {}        # (org, space): does bit HNSW + rerank pass its recall check? Absent: not checked yet
        self._bq_at: dict[tuple[str, int], float] = {}    # when this process last read (or started reading) the stored verdict
        # (org, space): until when (monotonic) this process does not claim a check, because it could not write the claim or the verdict,
        # the verdict it found but could not store (None: the stored one serves), and when that check began
        self._held: dict[tuple[str, int], tuple[float, float | None, datetime | None]] = {}
        self._verdict_gen: dict[tuple[str, int], int] = {}   # bumped by validate_space: a verdict read begun before it is dropped
        self._checks: set[asyncio.Task] = set()
        self._own_placement = False                        # connect() made the policy (it holds this connection's database), so disconnect() drops it
        self._lifecycle = asyncio.Lock()                   # one connect or disconnect at a time: two connects must not both acquire the runtime

    @classmethod
    async def create(
        cls, config: ConfigurationService | PgVectorConfig
    ) -> PgVectorService:
        service = cls(config)
        await service.connect()
        return service

    # Lifecycle ---------------------------------------------------------

    async def _load_config(self) -> PgVectorConfig:
        if isinstance(self.config_service, PgVectorConfig):
            return self.config_service
        raw = await self.config_service.get_config(config_node_constants.PGVECTOR.value)
        return PgVectorConfig.from_dict(raw if isinstance(raw, dict) else None)

    async def connect(self) -> None:
        async with self._lifecycle:
            if self._db is not None:
                return
            cfg = await self._load_config()
            try:
                db = await acquire_db(cfg.to_db_config())
            except CapabilityError as e:
                raise PgVectorUnsupportedError(str(e)) from e
            try:
                version = db.capabilities.versions.get("vector") if db.capabilities else None
                if version is None:
                    raise PgVectorUnsupportedError(
                        "pgvector extension is not installed in this database "
                        "(run CREATE EXTENSION vector WITH SCHEMA ext as a privileged role)"
                    )
                self.pg_capabilities = evaluate(db.capabilities.pg_major, version, strict=cfg.strict)
            except BaseException:
                await release_db(cfg.to_db_config())
                raise
            self._cfg, self._db, self._catalog = cfg, db, Catalog(db, cfg.catalog_ttl)
            self._sizer, self._sampler = dense.Sizer(db, cfg.search), Sampler(db, cfg.search)
            if self.placement is None and cfg.placement == "own_leaf":
                self.placement, self._own_placement = OwnLeafPolicy(db, wait=cfg.placement_wait), True
            logger.info(
                "pgvector provider ready (PostgreSQL %s, pgvector %s, safe_mode=%s)",
                self.pg_capabilities.pg_major,
                self.pg_capabilities.pgvector_version,
                self.pg_capabilities.hnsw_safe_mode,
            )

    async def disconnect(self) -> None:
        async with self._lifecycle:
            if self._db is None:
                return
            cfg, self._db, self._catalog = self._cfg, None, None
            for task in self._checks:
                task.cancel()
            if self._sampler is not None:
                await self._sampler.close()
            if self._sizer is not None:
                self._sizer.close()
            self._sizer = self._sampler = None
            if self._own_placement:
                self.placement, self._own_placement = None, False
            await release_db(cfg.to_db_config())

    def _assert_connected(self) -> tuple[KernelDB, Catalog]:
        if self._db is None or self._catalog is None:
            raise PgVectorError("pgvector provider is not connected")
        return self._db, self._catalog

    @property
    def _safe_mode(self) -> bool:
        return bool(self.pg_capabilities and self.pg_capabilities.hnsw_safe_mode)

    # Identity, capabilities, health -------------------------------------

    def get_service_name(self) -> str:
        return "pgvector"

    def get_service(self) -> PgVectorService:
        return self

    def get_service_client(self) -> object:
        return self._assert_connected()[0]

    def wire_costs(self) -> WireCosts:
        # `.6g` <= 12 characters + ","; 20 B per term (bigint[] 4 + 8, real[] 4 + 4); per_point the fixed columns. Bounded for
        # flushes of 2 or more points and memberships of at most 20 ids: a larger membership is sent once per record, not per point.
        # per_flush: the statement's text, which the client re-sends in a Parse (two Parse messages) on every call when its
        # statement cache is off, as behind a pooler, or on a cache miss; plus the fixed parameters and the Bind, Execute and
        # Sync framing. A flush runs the insert and then, for points that already exist, the update: the larger one is bounded.
        per_flush = 736 + 2 * max(len(writes._INSERT_NEW.encode()), len(writes._UPDATE_OLD.encode()))
        return WireCosts(per_point=256, dense_per_dim=13, sparse_per_nnz=20, payload_factor=1.0, per_key=0, text_escaped=False, per_flush=per_flush)

    def exact_search_max_points(self) -> int:
        """The exact tiers' reach (``e0x`` scans up to 4 x ``n_e0`` candidates), read from this store's tuning so there is no second
        constant to drift from it; bounded so one search's vrid list stays a size every store's filter takes."""
        return min(4 * self._cfg.search.n_e0, EXACT_SEARCH_MAX_POINTS)

    def get_capabilities(self) -> VectorDBCapabilities:
        return _CAPABILITIES

    async def get_collection_stamp(self, collection_name: str) -> str | None:
        _, catalog = self._assert_connected()
        return await catalog.stamp(collection_name)

    async def set_collection_stamp(self, collection_name: str, stamp: str) -> str:
        _, catalog = self._assert_connected()
        return await catalog.set_stamp(collection_name, stamp)

    async def orgs_of_virtual_records(self, virtual_record_ids: list[str]) -> dict[str, set[str]] | None:
        _, catalog = self._assert_connected()
        return await catalog.orgs_of_vrids(virtual_record_ids)

    async def other_orgs_hold_virtual_record(self, virtual_record_id: str, org_id: str) -> bool:
        """A vetted function answers it (true or false, never which org): a scroll here reads one org only."""
        db, _ = self._assert_connected()

        async def read(tx: Tx) -> bool:
            return await tx.fetchval("/* pipeshub:pgvector.vrid_held_elsewhere */ SELECT retrieval.vrid_held_elsewhere($1)", virtual_record_id)

        with org_scope(org_id):
            return bool(await db.run(read, custom_plan=True))

    def record_index_writer(self) -> PgRecordIndexWriter | None:
        # None, as the interface answers for a store without a writer: the caller runs detached, where a raise is lost.
        if self._db is None:
            logger.warning("record_index.v2.unsupported", extra={"store": "pgvector", "reason": "not_connected"})
            return None
        return PgRecordIndexWriter(self._db)

    def transient_search_error(self, error: BaseException) -> SearchFailureKind | None:
        return classify_pg_search_error(error)

    async def health_check(self) -> VectorDBHealth:
        if self._db is None:
            return VectorDBHealth(
                status=HealthStatus.UNHEALTHY, message="Not connected"
            )
        start = time.monotonic()
        try:
            await self._catalog.collections()
        except Exception as e:
            logger.warning("pgvector health check failed: %s", error_text(e))       # the detail (host, port, driver text) stays in the log
            return VectorDBHealth(status=HealthStatus.UNHEALTHY, message=f"catalog unreachable ({type(e).__name__})")
        return VectorDBHealth(
            latency_ms=round((time.monotonic() - start) * 1000, 2),
            server_version=f"pgvector {self.pg_capabilities.pgvector_version}",
        )

    # Filters ------------------------------------------------------------

    async def filter_collection(
        self,
        filter_mode: str | FilterMode = FilterMode.MUST,
        must: dict[str, FilterValue] | None = None,
        should: dict[str, FilterValue] | None = None,
        must_not: dict[str, FilterValue] | None = None,
        min_should_match: int | None = None,
        max_values: dict[str, int] | None = None,
        ranges: Mapping[str, tuple[int | None, int | None]] | None = None,
        **filters: FilterValue,
    ) -> FilterExpression:
        return build_filter_expression(
            filter_mode,
            must=must,
            should=should,
            must_not=must_not,
            min_should_match=min_should_match,
            max_values=max_values, ranges=ranges,
            extra_kwargs=filters or None,
            build_conditions=build_generic_conditions,
        )

    # Collections ---------------------------------------------------------

    async def create_collection(
        self, collection_name: str = "records", config: CollectionConfig | None = None
    ) -> None:
        """Adds the collection to the catalog (a jobs path). An org's embedding space is not created here: the first write of
        an org adopts the space of its vectors."""
        _, catalog = self._assert_connected()
        cfg = config or CollectionConfig()
        # Every space is stored one way: halfvec originals, a 1-bit copy searched by
        # bit HNSW against a 1-bit query, then a halfvec rerank. PostgreSQL's buffer
        # cache places everything, so no tier can be chosen.
        refuse_unsupported(
            "pgvector", collection_name, cfg,
            quantization_ok=_pgvector_quantization_ok, allowed_tiers={},
        )
        if await catalog.collection(collection_name) is not None:
            raise CollectionAlreadyExistsError(collection_name)
        await catalog.create_collection(
            collection_name, sparse_enabled=cfg.enable_sparse, sparse_idf=cfg.sparse_idf
        )

    async def get_collections(self) -> list[CollectionRow]:
        return await self._assert_connected()[1].collections()

    async def get_collection(self, collection_name: str) -> CollectionRow:
        return await self._assert_connected()[1].require_collection(collection_name)

    async def get_collection_info(self, collection_name: str) -> VectorCollectionInfo:
        """Dimension and point count are the calling org's (its active space); with no org in context only existence is known."""
        db, catalog = self._assert_connected()
        row = await catalog.collection(collection_name)
        if row is None:
            return VectorCollectionInfo(name=collection_name, exists=False)
        org = ambient_org()
        space = await catalog.active_space(org, real_time=True) if org else None
        if space is None:
            return VectorCollectionInfo(name=collection_name, exists=True)
        points = await db.run(
            lambda tx: reads.count(tx, org, row.collection_id, space.space_id),
            custom_plan=True, timeout_ms=current_statement_timeout_ms(),
        )
        return VectorCollectionInfo(
            name=collection_name, exists=True, dense_dimension=space.dim, points_count=points
        )

    async def org_space_accepts(self, identity: str | None, dimension: int, current_identity: str | None = None) -> bool:
        """Whether changing to ``identity`` (``provider:model:dimension``) of ``dimension`` fits the org's active space. A named space
        takes its own model only. A nameless space (written before records were stamped) that holds points is read as named by the
        model configured now (``current_identity``): what the config says is what wrote them. Without it, it takes any model."""
        space = await self._assert_connected()[1].active_space(require_org(ambient_org()), real_time=True)
        if space is None or space.dim != dimension:
            return False
        if space.effective_model != UNKNOWN_MODEL:
            return space.effective_model == identity
        if not await self.org_holds_points():
            return True
        return identity is not None and identity == current_identity

    async def org_holds_points(self, except_collection: str | Sequence[str] | None = None) -> bool:
        db, catalog = self._assert_connected()
        org = require_org(ambient_org())
        names = [except_collection] if isinstance(except_collection, str) else list(except_collection or ())
        skipped = [await catalog.collection(name) for name in names]
        skip_ids = [c.collection_id for c in skipped if c] or [0]      # collection ids start at 1

        async def read(tx: Tx) -> bool:
            return await tx.fetchval(
                "/* pipeshub:pgvector.org_holds_points */ SELECT EXISTS (SELECT 1 FROM retrieval.points WHERE org_id = $1 "
                "AND collection_id <> ALL($2::smallint[]))",
                org, skip_ids,
            )

        with org_scope(org):
            return bool(await db.run(read, custom_plan=True))

    async def collection_exists(self, collection_name: str) -> bool:
        return await self._assert_connected()[1].collection(collection_name) is not None

    async def delete_collection(self, collection_name: str) -> None:
        """Hides the collection at once (a jobs path); its rows are unreachable and the maintenance job removes them. A collection
        that is not there is not an error, as on the other providers."""
        catalog = self._assert_connected()[1]
        if not await catalog.mark_deleting(collection_name):
            logger.info("pgvector collection '%s' was not there to delete", collection_name)

    async def create_index(
        self, collection_name: str, field_name: str, field_schema: dict
    ) -> None:
        """Accepted and ignored: the indexes are fixed by the schema (promoted columns, the membership table)."""
        return

    async def existing_payload_indexes(self, collection_name: str, fields: Mapping[str, dict]) -> frozenset[str] | None:
        """All of them: the schema fixes the indexes, so there is never one left to create (``create_index`` ignores it)."""
        return frozenset(fields)

    # Spaces --------------------------------------------------------------

    async def _space_for_write(self, org: str, dim: int, models: set[str]) -> OrgSpace:
        """The org's space for vectors of ``dim`` (and the named model): an active or shadow space that matches, else, when the
        org has no active space yet, the space the vectors themselves define. Anything else is a SpaceMismatch."""
        catalog = self._assert_connected()[1]
        if len(models) > 1:
            raise SpaceMismatch("a batch of points must come from one embedding model")
        model = next(iter(models), None)
        spaces = await catalog.org_spaces(org)
        found = _match(spaces, dim, model)
        if found:
            return await self._claim_name(catalog, org, found, model)
        if any(s.role == "active" for s in spaces):
            # The org's space is another model's or dimension: while the org holds no point it takes the space this write defines,
            # named as a first write names it (the database decides; a point that exists or lands meanwhile makes it refuse).
            observed_empty_at = time.time()
            if await catalog.replace_empty_space(org, model or UNKNOWN_MODEL, dim):
                await self._announce_space_replaced(org, model, observed_empty_at)
            # Whatever the answer, read the spaces again: a concurrent writer of this very model may have won the replacement.
            catalog.forget(org=org)
            found = _match(await catalog.org_spaces(org), dim, model)
            if found:
                return await self._claim_name(catalog, org, found, model)
            raise SpaceMismatch(
                f"the organisation has no embedding space for {model or 'unnamed'}-model vectors of dimension {dim}"
            )
        # No active space in our (possibly stale) view: adopt one. A concurrent first write may have adopted another, so the
        # space that comes back is matched again, exactly like a cached one.
        space = await catalog.activate_space(org, model or UNKNOWN_MODEL, dim)
        found = _match([space], dim, model)
        if found is None:
            raise SpaceMismatch(
                f"the organisation's embedding space is {space.effective_model} with dimension {space.dim}, not {model or 'unnamed'}-model vectors of dimension {dim}"
            )
        return found

    def add_space_replaced_listener(self, listener: Callable[[str, str | None, float], Awaitable[object]]) -> None:
        """Call ``listener(org, model, observed_empty_at)`` after an org's empty space was replaced by a write's own.

        The holder of the configuration store (not this provider) uses it to drop a pin that described the old space.
        """
        self.__dict__.setdefault("_space_replaced_listeners", []).append(listener)

    async def _announce_space_replaced(self, org: str, model: str | None, observed_empty_at: float) -> None:
        for listener in self.__dict__.get("_space_replaced_listeners", []):
            try:
                await listener(org, model, observed_empty_at)
            except Exception:  # a pin that could not be checked is claimed or refused by the write that follows
                logger.warning("a space-replaced listener failed", exc_info=True)

    @staticmethod
    async def _claim_name(catalog: Catalog, org: str, space: OrgSpace, model: str | None) -> OrgSpace:
        """A nameless space (adopted by a write that carried no model: points of releases before records were stamped) takes any
        model of its dimension until the first stamped write names it; from then on it takes that model only."""
        if not model or space.model != UNKNOWN_MODEL or space.named_by:
            return space
        if (named := await catalog.name_space(org, model)) != model:
            raise SpaceMismatch(f"the organisation's embedding space is {named}, not {model}")
        return dataclasses.replace(space, named_by=model)

    async def _active_space(self, org: str) -> OrgSpace | None:
        return await self._assert_connected()[1].active_space(org)

    # Reads and search: the changes that follow ---------------------------------------------------------------------

    # Reads ---------------------------------------------------------------------------------------------------------

    async def scroll(
        self,
        collection_name: str,
        scroll_filter: FilterExpression,
        limit: int,
        offset: str | None = None,
        with_payload: list[str] | None = None,
    ) -> ScrollResult:
        """A page of the org's points that match the filter, ordered by insertion; the filter must pin ``metadata.orgId``. The offset is
        opaque and belongs to the org that got it. A missing collection is an error; an org with no embedding space yet has no points."""
        db, catalog = self._assert_connected()
        org = _filter_org(scroll_filter)
        if not 1 <= limit <= MAX_SCROLL_LIMIT:
            raise ValueError(f"scroll limit must be between 1 and {MAX_SCROLL_LIMIT}")
        coll = await catalog.require_collection(collection_name)
        with org_scope(org):
            space = await catalog.active_space(org, real_time=True)
            if space is None:
                return ScrollResult(points=[], next_offset=None)
            compiled = compile_filter(scroll_filter, first_param=5)
            points, nxt = await db.run(
                lambda tx: reads.scroll(tx, org, coll.collection_id, space.space_id, compiled, limit, offset, with_payload or None),
                custom_plan=True,
            )
        return ScrollResult(points=points, next_offset=nxt)

    async def fence_time(self) -> datetime:
        """The database's clock: what the compare-and-set fence of the group rows is measured in for a writer that asks, so that the clocks of
        the hosts that write do not have to agree."""
        db, _ = self._assert_connected()
        return await db.run(lambda tx: tx.fetchval("/* pipeshub:pgvector.fence_time */ SELECT clock_timestamp()"), idempotent=True, custom_plan=True)

    async def group_clock_skew(self, org_id: str, *, min_ahead_seconds: float = 30.0) -> tuple[int, float]:
        """``(rows, seconds)``: how many of the org's group rows were computed more than ``min_ahead_seconds`` after the database's clock, and by how
        much the furthest is: rows a writer timed with its own clock, which was ahead (a write that names no time takes the database's). A row more
        than 30 s ahead orders against nothing: the next write of its group, a rewrite included, replaces it (`writes.write_groups`). A row less far
        ahead refuses an earlier writer, a rewrite included, until the clock passes it, which takes at most 30 s.

        shortcut: reads the org's group rows without an index on ``computed_at``; it is an operator command, so run it when asked, not per request."""
        db, _ = self._assert_connected()
        org = require_org(org_id)
        with org_scope(org):
            row = await db.run(lambda tx: tx.fetchrow(
                """/* pipeshub:pgvector.group_clock_skew */
                SELECT count(*) AS n, coalesce(extract(epoch FROM max(computed_at) - clock_timestamp()), 0) AS ahead
                FROM retrieval.point_groups WHERE org_id = $1 AND computed_at > clock_timestamp() + make_interval(secs => $2::float8)""",
                org, float(min_ahead_seconds)), idempotent=True, custom_plan=True)
        return int(row["n"]), float(row["ahead"])

    async def unreadable_group_rows(self, org_id: str) -> int:
        """How many of the org's group rows hold a stamp a served search trusts (this version and generation, with connectors) of a deciding kind but a
        NULL list its rule reads (a data fault): such a list admits nothing on its own, so a served search can hide their points (a union or
        intersection row may still pass on its other list). A stale stamp is left to the request's arms, and a container stamp reads only lists that
        cannot be NULL, so neither is counted.

        shortcut: reads the org's group rows without an index on the stamp; an operator command, run it when asked, not per request."""
        db, _ = self._assert_connected()
        org = require_org(org_id)
        with org_scope(org):
            n = await db.run(lambda tx: tx.fetchval(
                """/* pipeshub:pgvector.unreadable_group_rows */
                SELECT count(*) FROM retrieval.point_groups
                WHERE org_id = $1 AND scope_stamp IN ('container', 'union', 'intersection', 'override') AND scope_version = $2::int
                  AND scope_generation = $3::int AND cardinality(connector_ids) > 0
                  AND ((scope_stamp <> 'container' AND acl_scope IS NULL) OR (scope_stamp IN ('union', 'intersection') AND path_ids IS NULL))""",
                org, SCOPE_FIELDS_VERSION, current_scope_generation()), idempotent=True, custom_plan=True)
        return int(n)

    async def count_points(self, collection_name: str, count_filter: FilterExpression) -> int:
        db, catalog = self._assert_connected()
        org = _filter_org(count_filter)
        coll = await catalog.require_collection(collection_name)
        with org_scope(org):
            space = await catalog.active_space(org, real_time=True)
            if space is None:
                return 0
            compiled = compile_filter(count_filter, first_param=4)
            return int(await db.run(
                lambda tx: reads.count_filtered(tx, org, coll.collection_id, space.space_id, compiled),
                custom_plan=True, timeout_ms=current_statement_timeout_ms(),
            ))

    async def retrieve_points(self, collection_name: str, ids: list[str]) -> list[VectorPoint]:
        """The points with these ids in the request's org, in the order asked; ids that name no point (or are no UUID) are left out.
        The interface carries no org: it is the request's."""
        db, catalog = self._assert_connected()
        org = ambient_or_required()
        coll = await catalog.require_collection(collection_name)
        space = await catalog.active_space(org, real_time=True)
        wanted = _ids(ids)
        if space is None or not wanted:
            return []
        found = await db.run(lambda tx: reads.retrieve(tx, org, coll.collection_id, space.space_id, wanted), custom_plan=True)
        position = {str(i): n for n, i in enumerate(wanted)}
        return sorted(found, key=lambda p: position.get(str(p.id), len(position)))

    async def scroll_with_vectors(self, collection_name: str, scroll_filter: FilterExpression, limit: int, offset: str | None = None) -> ScrollResult:
        """``scroll`` returning each point whole: its payload, its dense vector (the halfvec column) and its sparse terms (the postings)."""
        db, catalog = self._assert_connected()
        org = _filter_org(scroll_filter)
        if not 1 <= limit <= MAX_SCROLL_LIMIT:
            raise ValueError(f"scroll limit must be between 1 and {MAX_SCROLL_LIMIT}")
        coll = await catalog.require_collection(collection_name)
        with org_scope(org):
            space = await catalog.active_space(org, real_time=True)
            if space is None:
                return ScrollResult(points=[], next_offset=None)
            compiled = compile_filter(scroll_filter, first_param=5)
            points, nxt = await db.run(
                lambda tx: reads.scroll(tx, org, coll.collection_id, space.space_id, compiled, limit, offset, None, vectors=True),
                custom_plan=True,
            )
        return ScrollResult(points=points, next_offset=nxt)

    async def existing_point_ids(self, collection_name: str, ids: list[str]) -> set[str]:
        """Which of these ids have a live point in the request's org, reading no payload; real time like ``retrieve_points``."""
        db, catalog = self._assert_connected()
        org = ambient_or_required()
        coll = await catalog.require_collection(collection_name)
        space = await catalog.active_space(org, real_time=True)
        wanted = _ids(ids)
        if space is None or not wanted:
            return set()
        return await db.run(lambda tx: reads.existing_ids(tx, org, coll.collection_id, space.space_id, wanted), custom_plan=True)

    # Search ----------------------------------------------------------------------------------------------------------

    async def query_nearest_points(
        self, collection_name: str, requests: list[HybridSearchRequest]
    ) -> list[list[SearchResult]]:
        """The dense and lexical legs of each request, fused as the other providers fuse them (reciprocal-rank score, summed over the legs a
        point is in, ``1 / (2 + index)`` for a one-leg answer; ties by id; ``limit`` results). Every request names its org in its filter and only that org's points in its embedding space are
        searched; an empty accessible list in the filter finds nothing. The requests of a call run a few at a time. A leg that cannot run
        in its tier is answered by the bounded exact path, counted, logged and flagged on every result (``SearchResult.degraded``).
        A leg is ``min(2 * limit, 2000)`` rows (the lexical leg at most 1,000). A lexical leg that runs out of time or fails answers nothing and
        flags the result. An answer that is empty because no leg could run raises :class:`SearchBusy`, never an empty list. The legs run as separate statements, one unit of work each."""
        coll = await self._assert_connected()[1].require_collection(collection_name)
        gate = asyncio.Semaphore(self._cfg.search.request_concurrency)

        async def one(req: HybridSearchRequest) -> list[SearchResult]:
            async with gate:
                return await self._search_one(coll, req)

        tasks = [org_context.spawn_in_request(one(r), name="pgvector-search") for r in requests]
        try:
            return list(await asyncio.gather(*tasks))
        except BaseException:
            for t in tasks:               # one request failed (or the call was cancelled): the others stop instead of finishing in the background
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def _search_one(self, coll: CollectionRow, req: HybridSearchRequest) -> list[SearchResult]:
        db, catalog = self._assert_connected()
        if req.filter is None:
            raise OrgRequired("a search needs a filter that names the organisation")
        org = _filter_org(req.filter)
        if not 1 <= req.limit <= MAX_SEARCH_LIMIT:
            raise ValueError(f"a search limit must be between 1 and {MAX_SEARCH_LIMIT}")
        if req.sparse_query is not None and len(req.sparse_query.indices) != len(req.sparse_query.values):
            raise ValueError("a sparse query's indices and values must have the same length")        # as Qdrant refuses it; [] and [] is the empty query
        sparse = req.sparse_query if req.sparse_query is not None and req.sparse_query.indices and coll.sparse_enabled else None
        if req.dense_query is None and sparse is None:
            if req.sparse_query is not None and req.sparse_query.indices:
                raise SparseLegUnavailable(f"collection '{coll.name}' keeps no sparse vectors")
            return []
        if sparse is not None:
            lexical.terms_of(sparse)           # a malformed lexical query is refused before either leg runs
        scope = asked = scope_of(req.filter, req.scope_filter)
        cfg = self._cfg.search
        with org_scope(org):
            if scope.apps is not None and cfg.eliminate_all_apps:
                scope = scope.narrowed_to(await self._sizer.connectors(org, coll.collection_id, scope.apps))
            space = await catalog.active_space(org)
            if space is None:
                return []
            if req.dense_query is not None and len(req.dense_query) != space.dim:
                raise SpaceMismatch(f"the query has {len(req.dense_query)} dimensions; the organisation's embedding space has {space.dim}")
            leg = min(max(2 * req.limit, 1), _MAX_LEG)
            async with _leg_gate(db):
                legs = [org_context.spawn_in_request(self._dense(coll, req, org, space, scope, leg), name="pgvector-dense-leg")]
                if sparse is not None:
                    legs.append(org_context.spawn_in_request(
                        lexical.search(db, org, coll.collection_id, space.space_id, sparse, scope, min(leg, lexical.MAX_LEG), cfg, asked=asked), name="pgvector-lexical-leg"))
                try:
                    answers = list(await asyncio.gather(*legs))
                except BaseException:
                    for t in legs:               # a leg failed (or the request was cancelled): the other stops instead of finishing in the background
                        t.cancel()
                    await asyncio.gather(*legs, return_exceptions=True)
                    raise
            rows = [[pid for _, pid in leg_rows] for leg_rows, _ in answers]
            # the provider contract: an empty answer is flagged too. Every leg's reason is noted: an exact dense leg (quantization, complete) must not hide a
            # word search that ran out of time beside it. The hits carry the first one.
            reasons = [reason for _, reason in answers if reason]
            for reason in reasons:
                degraded_notice.note(reason)
            degraded = reasons[0] if reasons else None
            ranked = fusion.rrf(rows, req.limit)
            # The dense leg sees every candidate, so its empty answer is complete (the lexical leg's only when there is no dense query).
            # Empty because that leg could not run is not "nothing matched": busy, which the search retry answers as a timeout.
            if not ranked and (answers[0][1] == "overload" if req.dense_query is not None else answers[-1][1] in ("timeout", "error")):
                raise SearchBusy("the search could not run within its budget; try again")
            if not req.with_payload:
                return [SearchResult(id=pid, score=score, degraded=degraded) for pid, score in ranked]
            points = {p.id: p for p in await db.run(
                lambda tx: reads.retrieve(tx, org, coll.collection_id, space.space_id, _ids([pid for pid, _ in ranked])), custom_plan=True)}
            return [SearchResult(id=pid, score=score, payload=points[pid].payload, degraded=degraded) for pid, score in ranked if pid in points]

    async def _dense(self, coll: CollectionRow, req: HybridSearchRequest, org: str, space: OrgSpace, scope: Scope, leg: int) -> tuple[list[tuple[int, str]], str | None]:
        """The dense leg (none when the request has no dense query): ``(rows, degraded)``."""
        if req.dense_query is None:
            return [], None
        cfg = self._cfg.search
        q = dense.Query(org, coll.collection_id, space.space_id, space.dim, space.metric, writes.halfvec_text(req.dense_query), scope, leg)
        bq_ok = self._bq.get((org, space.space_id), True) and self.pg_capabilities.bit_hnsw
        exact = {"exact": True} if req.exact else {}
        found, sizing = await dense.search(self._assert_connected()[0], self._sizer, q, cfg, bq_ok=bq_ok, **exact)
        self._after_dense(q, found, sizing, space.space_id)
        return found.rows, found.degraded

    def _after_dense(self, q: dense.Query, found: dense.Leg, sizing: dense.Sizing, space_id: int) -> None:
        """Work after a dense leg: offer the recall sample and, the first time this process serves an org's space from the vector
        index, make sure the space has a current quantisation verdict (stored; a scan only when none is due)."""
        key = (q.org, space_id)
        # a space served bounded by its verdict keeps reading it too: else a pass, a recheck or the end of a hold never reaches this process
        if ((found.plan.tier in (dense.Tier.H, dense.Tier.H_DEEP) or not self._bq.get(key, True)) and self._cfg.search.validate_quantization
                and time.monotonic() - self._bq_at.get(key, float("-inf")) > self._cfg.search.verdict_ttl_s):
            # The first time, and then every verdict_ttl_s: read the stored verdict (another process may have stored one, or the last one
            # may be due again) and check when none is current. The index serves until a verdict says otherwise.
            self._bq.setdefault(key, True)
            self._bq_at[key] = time.monotonic()
            task = org_context.spawn_detached(self._check_space(q, space_id, max(sizing.leaf_rows, sizing.n_hat)), name="pgvector-bit-recall-check")
            self._checks.add(task)
            task.add_done_callback(self._checks.discard)
        if found.degraded not in ("overload", "quantization"):
            self._sampler.offer(Sample(q, frozenset(sk for sk, _ in found.rows), "degraded" if found.degraded else found.plan.tier.value,
                                       found.plan.share_band, sizing.n_hat), rolled=False)

    async def _check_space(self, q: dense.Query, space_id: int, rows: int) -> None:
        t = self._cfg.search
        key = (q.org, space_id)
        gen = self._verdict_gen.get(key, 0)
        try:
            with org_scope(q.org):
                stored = await validate.load(self._db, t, q.org, space_id)
                if self._verdict_gen.get(key, 0) != gen:
                    return                                                 # a check on demand set a newer verdict meanwhile
                until, own, own_at = self._held.get(key, (float("-inf"), None, None))   # after the read: another check may have held one
                held = time.monotonic() < until
                # a verdict stored by a check that began after this process's own is newer: it serves, and the hold only keeps off claims
                newer = stored.checked_at is not None and (own_at is None or stored.checked_at > own_at)
                recall = own if held and own is not None and not newer else stored.recall
                if recall is not None:
                    self._bq[key] = recall >= t.validate_floor
                else:
                    self._bq.pop(key, None)                                # none stored, and no own verdict held: the default serves
                if held or not stored.due:
                    return
                try:
                    started = await validate.claim(self._db, t, q.org, space_id)
                    if started is None:
                        return                                             # another process runs it, or stored a verdict
                except (WritesRefused, asyncpg.PostgresError) as e:
                    if not isinstance(e, WritesRefused) and e.sqlstate not in _WRITE_REFUSED:
                        raise                                              # a passing failure: the next verdict read claims again
                    self._apply_if_current(key, gen, None, refused=e)      # a scan nobody can record would be repeated by every process
                    return
                try:
                    samples = validate.samples_for(t, rows)
                    mean = await validate.bit_recall(self._db, t, q.org, q.collection_id, space_id, q.dim, q.metric, samples=samples)
                except (dense.Rejected, DbError):
                    return                                                 # no slot or no time: the claim holds the back-off
                if mean is None:
                    return                                                 # no points (an index leg implies some): the claim's back-off stands
                if self._verdict_gen.get(key, 0) != gen:
                    return                                                 # a check on demand finished during the scan: its verdict stands
                try:
                    if not await validate.save(self._db, q.org, space_id, mean, samples, started_at=started):
                        return                                             # a check that began later stored its verdict: the next read applies it
                except (DbError, asyncpg.PostgresError) as e:
                    self._apply_if_current(key, gen, mean, refused=e, began=started)
                else:
                    self._apply_if_current(key, gen, mean)
                if mean < t.validate_floor:
                    logger.warning("bit HNSW + rerank finds %.3f of the exact neighbours in this embedding space (floor %.2f): "
                                   "searches above the exact-scan size are served by a bounded path and flagged", mean, t.validate_floor)
        except Exception:
            logger.exception("bit-quantisation check failed; the stored verdict, or the vector index, keeps serving this space")

    def _apply_if_current(self, key: tuple[str, int], gen: int, recall: float | None, *, refused: BaseException | None = None,
                          began: datetime | None = None) -> None:
        """Apply what a check found after an await (its claim, its save) unless a check on demand set a newer verdict meanwhile.
        ``recall``: the verdict found (None: none); ``refused``: the write that failed, so this process holds ``recall``; ``began``: its claim's time."""
        if self._verdict_gen.get(key, 0) != gen:
            return
        if refused is not None:
            self._hold(key, recall, refused, began)
        if recall is not None:
            self._bq[key] = recall >= self._cfg.search.validate_floor

    def _hold(self, key: tuple[str, int], recall: float | None, error: BaseException, began: datetime | None = None) -> None:
        """This process could not write the check's claim or verdict: it keeps ``recall`` (None: the stored verdict) until a check that
        began after ``began`` stores one, and claims no check for ``check_backoff_s``, instead of scanning again at every verdict read."""
        backoff = self._cfg.search.check_backoff_s
        self._held[key] = (time.monotonic() + backoff, recall, began)
        if log_once("pgvector.space_check.unrecorded", backoff):
            logger.warning("pgvector: this process cannot record the quantisation check (%s); it runs no check for %.0f s and %s serves",
                           type(error).__name__, backoff, "its own verdict" if recall is not None else "the stored verdict")

    async def _count_points(self, org: str, collection_id: int, space_id: int) -> int:
        """The org's live points of the collection and space (how many samples the check can afford)."""
        return int(await self._assert_connected()[0].run(lambda tx: reads.count(tx, org, collection_id, space_id), custom_plan=True) or 0)

    async def validate_space(self, collection_name: str, org_id: str) -> float | None:
        """Runs the quantisation check for the org's active space now (None: no points), stores the verdict and applies it: below
        the floor the space is served by the bounded path, above it by the index. Returns the verdict applied: the stored one when a
        check that began later stored its verdict first."""
        db, catalog = self._assert_connected()
        coll = await catalog.require_collection(collection_name)
        t = self._cfg.search
        with org_scope(require_org(org_id)) as org:
            space = await catalog.active_space(org)
            if space is None:
                return None
            samples = validate.samples_for(t, max(await self._count_points(org, coll.collection_id, space.space_id), 1))
            mean = await validate.bit_recall(db, t, org, coll.collection_id, space.space_id, space.dim, space.metric, samples=samples)
            if mean is not None:
                if not await validate.save(db, org, space.space_id, mean, samples):
                    mean = (await validate.load(db, t, org, space.space_id)).recall   # a check that began later stored its verdict: it serves
                key = (org, space.space_id)
                self._verdict_gen[key] = self._verdict_gen.get(key, 0) + 1
                if mean is not None:
                    self._bq[key] = mean >= t.validate_floor
                self._held.pop(key, None)                                  # a verdict this process held must not replace the stored one
        return mean


    # Writes --------------------------------------------------------------

    async def upsert_points(
        self, collection_name: str, points: list[VectorPoint], *, computed_at: datetime | None = None
    ) -> None:
        """``computed_at``: when the membership arrays the points carry were read from the graph (default: the database's clock when the call starts,
        never a host's). A group's arrays are replaced only by a writer with a later time, so an index run that read its arrays before the membership
        sync wrote newer ones passes the time it read them and loses to the sync; without it the call time is used, which is right for a run that
        reads the graph and writes at once and makes the last writer win otherwise. Every batch of the call writes at that one time: a sync that
        commits between two batches keeps its newer arrays."""
        if not points:
            return
        db, catalog = self._assert_connected()
        orgs = {require_org(((p.payload or {}).get("metadata") or {}).get("orgId")) for p in points}
        if len(orgs) != 1:
            raise OrgMismatch("a batch of points must belong to one organisation")
        coll = await catalog.require_collection(collection_name)
        if computed_at is None:
            with org_scope(next(iter(orgs))):
                computed_at = await self.fence_time()
        for start in range(0, len(points), writes.UPSERT_BATCH):
            batch = writes.prepare(points[start:start + writes.UPSERT_BATCH])
            if len(set(batch.dims)) != 1:
                raise SpaceMismatch("a batch of points must carry vectors of one dimension")
            with org_scope(batch.org):
                if self.placement is not None:
                    await self.placement.before_first_write(batch.org)      # the org's leaf exists before its first row
                space = await self._space_for_write(batch.org, batch.dims[0], {m for m in batch.models if m})
                try:
                    await db.run(
                        lambda tx, batch=batch, space=space: writes.upsert(
                            tx, coll.collection_id, space.space_id, batch, computed_at, safe_mode=self._safe_mode),
                        write=True, idempotent=True, custom_plan=True,
                    )
                except asyncpg.ForeignKeyViolationError as e:       # the database's own guard: our view of the spaces was stale
                    catalog.forget(org=batch.org)
                    raise SpaceMismatch("the vectors do not fit the organisation's embedding space") from e

    async def delete_points(
        self,
        collection_name: str,
        filter: FilterExpression,  # noqa: A002 - IVectorDBService's parameter name
        refresh: bool = False,  # noqa: FBT001, FBT002 - IVectorDBService's signature
    ) -> None:
        if filter.is_empty():
            raise ValueError(
                "delete_points called with an empty filter — this would wipe the entire "
                "collection. Populate at least one filter condition (e.g. virtualRecordId)."
            )
        if not filter.has_positive_match():
            raise ValueError(
                "delete_points called with only array-length conditions — a point "
                "whose field is absent satisfies those too, so this would delete "
                "most of the collection. Pair it with a value match "
                "(e.g. connectorIds)."
            )
        db, catalog = self._assert_connected()
        org = _filter_org(filter)
        coll = await catalog.require_collection(collection_name)
        compiled = compile_filter(filter, first_param=3)
        with org_scope(org):
            while True:       # one transaction per batch, keyed on (org_id, point_sk)
                done = await db.run(
                    lambda tx: writes.delete_batch(tx, org, coll.collection_id, compiled, safe_mode=self._safe_mode),
                    write=True, idempotent=True, custom_plan=True,
                )
                if done < writes.DELETE_BATCH:
                    return

    async def delete_points_for_model_change(self, collection_name: str, filter: FilterExpression) -> None:  # noqa: A002
        """``delete_points`` with the jobs login, for an embedding-model change made in the query service: its login may only read
        the point tables, and the org's space is replaced only once it holds no point. The jobs role reads every org (its policy
        is not bound to one), so the scope is the statement's: the filter's one org, bound as a job context for the unit of work,
        and the one collection, as in ``delete_points``.

        In HNSW safe mode (pgvector below 0.8.4) the points are tombstoned, as by any delete there: the rows stay until the
        nightly maintenance removes them and rebuilds their index, and until then the org's space still counts them
        (``org_space_replace_empty``), so a write with the new model is refused (``SpaceMismatch``) and the memory reconciler
        refills the org on its first round after that. Removing the rows here would bring back the unrepaired index safe mode
        exists to prevent; the wait is logged."""
        if filter.is_empty() or not filter.has_positive_match():
            raise ValueError("delete_points_for_model_change needs a filter that matches by value, its org pinned")
        db, catalog = self._assert_connected()
        org = _filter_org(filter)
        coll = await catalog.require_collection(collection_name)
        compiled = compile_filter(filter, first_param=3)
        total = 0
        try:
            with org_context.for_org(org, job="pgvector.model_change"):    # refuses an org other than the request's (OrgMismatch)
                while True:
                    done = await db.run(
                        lambda tx: writes.delete_batch(tx, org, coll.collection_id, compiled, safe_mode=self._safe_mode),
                        jobs=True, write=True, idempotent=True, custom_plan=True,
                    )
                    total += done
                    if done < writes.DELETE_BATCH:
                        break
        except DbConfigError as e:
            if db.cfg.jobs_dsn:
                raise
            raise PgVectorError("an embedding-model change needs the jobs credential: set PGVECTOR_JOBS_DSN in this process") from e
        if total and self._safe_mode:
            logger.warning(
                "pgvector HNSW safe mode: %d point(s) of org %s in '%s', deleted for an embedding-model change, stay as tombstones "
                "until the nightly maintenance removes them; until then the org's embedding space is not replaced and a write "
                "with the new model is refused (SpaceMismatch). pgvector 0.8.4 or newer deletes them at once.",
                total, org, collection_name,
            )

    async def _write_payload(
        self, collection_name: str, payload: dict, org: str, *, ids: list[uuid.UUID] | None, expr: FilterExpression | None,
        computed_at: datetime | None, replace: bool,
    ) -> None:
        """Membership arrays go to the group rows behind the compare-and-set fence; every other key is merged into the stored
        payload. One transaction."""
        db, catalog = self._assert_connected()
        coll = await catalog.require_collection(collection_name)
        membership = writes.membership_of(payload)
        group_filter = compile_filter(expr, first_param=3) if expr is not None else None
        merge_filter = compile_filter(expr, first_param=5) if expr is not None else None

        async def run(tx: Tx) -> None:
            selected, merge_ids = ids, ids
            if membership and ids is None:
                # The group write changes what the filter may read (a stamp, a scope list, a membership array): choose the points once,
                # before it, and use that one selection for the group rows and for the point payloads.
                merge_ids = await writes.point_ids_matching(tx, org, coll.collection_id, group_filter)
                selected = merge_ids
            if membership and selected:
                keys = await writes.group_keys_of_ids(tx, org, coll.collection_id, selected)
                if keys:
                    await writes.write_groups(tx, org, coll.collection_id, dict.fromkeys(keys, membership), computed_at, allow_empty=True)
            if merge_ids is not None and not merge_ids:
                return                                           # the filter matched no point
            await writes.merge_payload(tx, org, coll.collection_id, payload, None if merge_ids is not None else merge_filter, merge_ids, replace=replace)

        with org_scope(org):
            await db.run(run, write=True, idempotent=True, custom_plan=True)

    async def update_payload_by_ids(
        self, collection_name: str, point_ids: list[str], payload: dict, *, org_id: str | None = None,
        computed_at: datetime | None = None,
    ) -> None:
        """Merge ``payload`` into the points of ``org_id`` with these ids; ids of another org are left alone. Ids alone do not name an
        org: without ``org_id`` the request's org is used, and none at all is ``OrgRequired`` (a blank ``org_id`` too)."""
        org = ambient_or_required() if org_id is None else require_org(org_id)
        ids = _ids(point_ids)
        if ids:
            await self._write_payload(collection_name, payload, org, ids=ids, expr=None, computed_at=computed_at, replace=False)

    async def overwrite_payload(
        self, collection_name: str, payload: dict, points: FilterExpression
    ) -> None:
        if points.is_empty():
            raise ValueError(
                "overwrite_payload called with an empty filter — it would replace the payload of "
                "every point in the collection. Populate at least one filter condition (e.g. virtualRecordId)."
            )
        await self._write_payload(collection_name, payload, _filter_org(points), ids=None, expr=points, computed_at=None, replace=True)

    async def set_payload(
        self,
        collection_name: str,
        payload: dict,
        filter: FilterExpression,  # noqa: A002 - IVectorDBService's parameter name
        refresh: bool = False,  # noqa: FBT001, FBT002 - IVectorDBService's signature
        *,
        computed_at: datetime | None = None,
    ) -> None:
        """``computed_at``: when the writer read the graph the arrays come from (default: now). A row is replaced only by a
        later one."""
        if filter.is_empty():
            raise ValueError(
                "set_payload called with an empty filter — this would update the entire "
                "collection. Populate at least one filter condition (e.g. virtualRecordId)."
            )
        await self._write_payload(collection_name, payload, _filter_org(filter), ids=None, expr=filter, computed_at=computed_at, replace=False)

