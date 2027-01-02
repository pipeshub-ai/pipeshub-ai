"""Query-side permission layer for knowledge-graph entity search.

Stored entity membership (``connectorIds``/``recordGroupIds`` on vector
points) is only a recall hint for the vector search: it is empty after a
backfill, only ever unioned (so it goes stale), and older points keep it in a
nested layout. Every access decision here is made against the graph instead,
through provider calls that raise on failure — a failed query surfaces as
``EntityAccessError``, never as "no access".

Two permission levels come from the app document's ``permissionModel``:
KB apps and ``APP_LEVEL`` connectors grant every record in the app;
``RECORD_LEVEL`` connectors (and apps with no model set) need a per-record
check even when the user can reach the record's group.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, TypeVar

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import spawn_in_request
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.entities import facet_value, remember_app_types
from app.modules.indexing.entity_facets import (
    EntityFacetsState,
    facets_complete,
    has_item_type,
    item_types_of,
)
from app.modules.record_index.packs import KindRule, pack_registry
from app.modules.retrieval.person_identity import (
    expand_person_nodes,
    is_address,
    non_members,
    people_of,
)
from app.modules.retrieval.selection_scope import (
    SelectionScope,
    candidate_filters,
    limits_rows,
    resolve_request_scopes,
    row_limit_key,
)
from app.modules.transformers.entity_vectorstore import (
    EntityFacetRequest,
    EntitySearchPass,
)
from app.services.graph_db.common.app_opens import app_opens
from app.services.graph_db.common.record_visibility import is_searchable_record
from app.services.graph_db.common.utils import (
    PERSON_EDGES_FROM_USER,
    PERSON_EDGES_TO_USER,
    PERSON_ENTITY_TYPE,
    PermittedEntityRows,
)
from app.services.graph_db.taxonomy import taxonomy_links
from app.utils.error_class import log_failure
from app.utils.turn_memo import call_memo
from harness_core.deadline import extra_s

if TYPE_CHECKING:
    from collections.abc import Awaitable, Coroutine, Iterable, Mapping

    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.services.graph_db.interface.graph_db_provider import (
        IGraphDBProvider,
        RowScope,
    )

logger = logging.getLogger(__name__)

RECORD_ENTITY_TYPE = "record"
RECORD_GROUP_ENTITY_TYPE = "record_group"
# An external organisation (a CRM account), reached through its records (KG-13).
ORGANIZATION_ENTITY_TYPE = "organization"
NAMED_ENTITY_TYPE = "named_entity"
TAXONOMY_ENTITY_TYPES: frozenset[str] = frozenset(
    {"department", "category", "subcategory", "topic", "language"}
)
SEARCHABLE_ENTITY_TYPES: frozenset[str] = TAXONOMY_ENTITY_TYPES | {
    RECORD_ENTITY_TYPE,
    RECORD_GROUP_ENTITY_TYPE,
    PERSON_ENTITY_TYPE,
    ORGANIZATION_ENTITY_TYPE,
    NAMED_ENTITY_TYPE,
}
# Named by the records extracted into them; departments are the org's list.
EXTRACTED_ENTITY_TYPES: frozenset[str] = TAXONOMY_ENTITY_TYPES - {"department"}

# Redis TAG queries get too long past this; the connector pass still covers
# these users, just with lower precision.
MAX_RG_FILTER_IDS = 2000
OVERFETCH_FACTOR = 3
# A small limit still checks this many matches, so a readable match ranked below a few refused ones is seen as cut.
OVERFETCH_MIN = 10
OVERFETCH_CAP = 50
MAX_EVALUATED_HITS = 40
SEARCH_DEADLINE_SECONDS = 4.0
# On a large entity collection under load the vector search alone can use the
# whole deadline, leaving no time for a single permission probe.
PROBE_MIN_SECONDS = 1.5
# The user's grants are one statement, which a graph store plans cold after a
# restart or a plan-cache eviction: seconds on Neo4j. A search reads them while
# the vector request runs and waits for what is left at most this long, outside
# SEARCH_DEADLINE_SECONDS, so a cold plan does not leave the probes no time.
# Past it the search fails closed (EntitySearchTimedOut).
ACCESS_RESOLVE_CAP_SECONDS = 20.0
# Probes may use the whole deadline; the spellings of the records they found
# are still looked up, as one keyed query.
NAME_LOOKUP_MIN_SECONDS = 1.0
# A listing scans in batches; past this it returns what it found with an
# offset to continue from, instead of running batch after batch.
LISTING_DEADLINE_SECONDS = 8.0
# Candidates each probe round walks per entity, newest first: a small first
# window keeps the common case cheap, later ones reach users whose readable
# records are older (KG-11). Bounded together by PROBE_ROUND_BUDGET.
PROBE_WINDOWS = (20, 180, 800)
# Candidates one probe round may walk across all its entities; every walked
# row is asked of the round's access check, so this bounds its batch.
PROBE_ROUND_BUDGET = 1500
LISTING_WINDOW_MIN = 100
LISTING_WINDOW_MAX = 500
MAX_SCAN_PER_CALL = 1000
# Server-side limit past the caller's deadline, so the client gives up first
# and the server stops shortly after instead of finishing abandoned work.
SERVER_TIMEOUT_GRACE_SECONDS = 0.5
PREVIEW_RECORD_COUNT = 3
# Of one entity found, the newest readable records a caller may choose the few it shows from (``with_more_records``), and
# how long reading them may take.
WIDER_RECORD_COUNT = 20
WIDER_SECONDS = 2.0
SEARCH_SCOPE_MAX_ENTITIES = 5
SEARCH_SCOPE_MAX_RECORDS = 500
SEARCH_SCOPE_MAX_SCAN = 2000
# Readable records one count reaches before it reports "at least" instead of a total.
COUNT_MAX_RECORDS = 1000

_T = TypeVar("_T")

class EntityAccessError(Exception):
    """Entity access could not be resolved. Callers report a failure; they
    must never treat this as the user having no access."""


class EntitySearchTimedOut(EntityAccessError):
    """The deadline passed before any match was confirmed reachable. Not an
    empty result: reported as "no entities matched", it reads as a fact."""

    log_error_class = "timeout"  # the search answers without this lookup


@dataclass(frozen=True)
class EntityAccessContext:
    org_id: str
    user_key: str
    app_level_app_ids: frozenset[str]
    record_level_app_ids: frozenset[str]
    record_group_ids: frozenset[str]
    app_names: Mapping[str, str]
    # Each app's connector (``JIRA``, ``LINEAR``, ...), which domain packs declare kinds by.
    app_types: Mapping[str, str] = field(default_factory=dict)
    # The apps whose last syncs left out messages posted only by apps (``appMessagesSkipped``).
    apps_skipping_app_messages: frozenset[str] = frozenset()
    # Apps of which the store lists no more than that the user may open some records: the access check decides each. They
    # are in no other set here, so a caller that does not ask for them (``reading_by_record``) reads none of their records,
    # and what it counts is then not all of it. One without an entry in ``app_names`` is not listed by name.
    by_record_app_ids: frozenset[str] = frozenset()
    # ``by_record_app_ids`` are among the apps above, each of their records decided by the check.
    reads_by_record: bool = False
    # Something the user may be able to open is not reached through this context, and it cannot be said what.
    left_out: bool = False
    # The turn's limit (a selection below app level, a saved agent's or a
    # project's sources): a record is used only when every scope admits it.
    # Empty when the turn reaches whole apps.
    row_scopes: tuple[RowScope, ...] = ()
    # The turn's dates (a search's ``time_range``) when a tool is held to them: every candidate query
    # bounds its records by them in the store, so lists, counts, offsets and probes are the dated ones.
    time_range: Mapping[str, Any] | None = None
    # What the turn's limit was declared from (its sources and filters), not what it resolved to: a listing's cursor
    # is bound to it (``listing_cursor``).
    declared_limit: tuple[Any, ...] = field(default=(), compare=False)
    # The person who asks, bound the same way: a service-account agent reads as its own identity for everyone.
    asked_by: str | None = field(default=None, compare=False)
    # The user's grants as the access check resolves them, read once for the
    # request this context lives in and reused by every check of it.
    _resolved_access: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def app_ids(self) -> frozenset[str]:
        return self.app_level_app_ids | self.record_level_app_ids

    @property
    def leaves_out(self) -> bool:
        """Whether the user may be able to open something that is not read through this context: nothing found is then not
        "none", and a list read to its end is not all there is."""
        return self.left_out or bool(self.by_record_app_ids and not self.reads_by_record)

    def reading_by_record(self) -> EntityAccessContext:
        """This context with the apps whose records are read one by one among its own; itself when there are none. For a
        caller that decides every record, and every container it names, by the access check, and shows neither in which
        container a record lies nor the lines of a count by kind of source (``RecordQueryResult.notes``, ``not_exact``): they
        speak of every source read, one that is not listed by name too."""
        if not self.by_record_app_ids or self.reads_by_record:
            return self
        return replace(self, record_level_app_ids=self.record_level_app_ids | self.by_record_app_ids, reads_by_record=True)

    def without_by_record(self) -> EntityAccessContext:
        """The reverse of ``reading_by_record``."""
        if not self.reads_by_record:
            return self
        return replace(self, record_level_app_ids=self.record_level_app_ids - self.by_record_app_ids, reads_by_record=False)

    def never_named(self, app_id: str) -> bool:
        """Whether the store gave ``app_id`` without a name, so that it is not listed by name."""
        return app_id in self.by_record_app_ids and app_id not in self.app_names

    def listed_by_name(self, app_ids: Iterable[str]) -> list[str]:
        """Those of ``app_ids`` that may be said to have been read."""
        return [i for i in app_ids if not self.never_named(i)]

    @property
    def limited_group_ids(self) -> frozenset[str]:
        """Record groups the turn's limit names (selection or bound), nested ones included."""
        return frozenset(g for scope in self.row_scopes if hasattr(scope, "groups") for g in scope.groups)

    def connector_scope(self, entity_type: str, entity_id: str) -> list[str]:
        """Connectors whose records may be listed for this entity. A record
        group the user cannot reach only lists records from app-level
        connectors, where app access alone grants them."""
        if entity_type == RECORD_GROUP_ENTITY_TYPE and entity_id not in self.record_group_ids:
            return sorted(self.app_level_app_ids)
        return sorted(self.app_ids)


@dataclass(frozen=True)
class EntityHit:
    """``name`` is what the user is shown. ``filter_name`` is the node's
    stored name, which the name-based graph filters match; it is not shown."""

    entity_id: str
    entity_type: str
    name: str
    score: float
    records: list[dict[str, Any]]
    more_records: bool
    filter_name: str = ""
    kind: str = ""
    """A named entity's kind (person, organization, ...); empty for other types."""
    indexing_status: str | None = None
    """A record hit's ``indexingStatus`` as the graph row has it; None for other types."""
    indexed: bool = True
    """False for a record hit whose content search cannot read yet. A graph row
    without the status key (an older provider) counts as indexed."""
    entity_ids: tuple[str, ...] = ()
    """Every node id of a person found as several (``person_identity``),
    ``entity_id`` first; empty when the hit is one node."""
    custom_kind: str = ""
    """The domain-pack kind a record or record group hit
    was found as, its graph row deciding; empty unless kinds were asked for."""
    custom_kind_app_id: str = ""
    """The app a kind hit's node belongs to, from the same row."""
    named_by: tuple[str, ...] = ()
    """The records that spell ``name`` so, for a type named by its records: whoever can open one can read it there. They
    need not be among ``records``."""

    @property
    def ids(self) -> tuple[str, ...]:
        return self.entity_ids or (self.entity_id,)

    @property
    def graph_filter_name(self) -> str:
        return self.filter_name or self.name


class EntitySearchHits(list[EntityHit]):
    """The entities an entity search confirmed the user can reach, best first.

    ``incomplete``: a match the user can reach may be missing, for one of two
    reasons, each its own flag. ``timed_out``: the deadline passed before some
    vector matches were checked at all, or before it was known whether a
    person named by an address may be listed. ``preparing``: an app's kind facets are
    still being prepared, so its points were searched unfiltered, and the top
    ones checked filled the request: an entity of the kind may rank below them.
    Every hit listed passed the access check either way; an unchecked match is
    left out, never guessed. Never set by what the check refused, which would
    reveal that an entity the user cannot read matched.

    ``cut``: confirmed hits that ranked past the limit, best first. Only
    confirmed hits, so they say nothing of an entity the user cannot reach;
    but the vector search has no score floor, so most are nearest neighbours,
    not matches, until a caller compares their names with the query.
    """

    def __init__(
        self, hits: Iterable[EntityHit] = (), *, incomplete: bool = False, preparing: bool = False,
        cut: Iterable[EntityHit] = (),
    ) -> None:
        super().__init__(hits)
        self.timed_out = incomplete
        self.preparing = preparing
        self.incomplete = incomplete or preparing
        self.cut: list[EntityHit] = list(cut)


@dataclass(frozen=True)
class EntityRecordPage:
    """``capped``: the entity has more records than the provider scans, so
    the page is newest within a sample and an end of paging is not the end
    of the entity's records.

    ``next_offset``: where the next page starts, for the next call inside the
    server (None: no page follows). A caller is given ``listing_cursor``'s cursor for it."""

    records: list[dict[str, Any]]
    next_offset: int | None
    capped: bool = False


@dataclass
class _Probe:
    hit: dict[str, Any]
    entity_id: str
    entity_type: str
    connector_ids: list[str]
    permitted: list[dict[str, Any]] = field(default_factory=list)
    # A record group the user reaches and the access check admits.
    admitted: bool = False
    exhausted: bool = False
    capped: bool = False
    walked: int = 0
    # The name whose records `named_by` holds; empty for the one the records decide on.
    found_as: str = ""
    named_by: tuple[str, ...] = ()


async def get_entity_access_context(
    graph_provider: "IGraphDBProvider | None",
    *,
    org_id: str,
    user_id: str,
    source_ids: Iterable[str] | None = None,
    strict: bool = False,
    exclude_app_ids: Iterable[str] | None = None,
    filters: Mapping[str, Any] | None = None,
) -> EntityAccessContext:
    """Resolve the apps and record groups the user can reach now, narrowed to
    the agent's configured sources.

    Read again for every tool call; several uses inside one call share one read
    (``turn_memo.call_memo``). Outside a tool call each use reads for itself.

    ``strict`` with no sources reaches nothing, as in retrieval: without it an
    empty scope means every app the user can access, which would widen a
    project or agent whose sources were all removed.

    ``source_ids`` are every app the turn touches, including one a selection
    or a bound covers only in part; ``filters`` then carry that limit, and
    the context holds it as ``row_scopes`` so no record outside it is used.

    Raises:
        EntityAccessError: the user's access or the turn's limit could not be read.
        SelectionTooLargeError, SelectionNotReadyError: the limit cannot be searched.
    """
    if not org_id or not user_id or graph_provider is None:
        raise EntityAccessError("Entity access needs an org, a user and a graph provider")

    scope = tuple(sorted({s for s in (source_ids or ()) if s}))
    excluded = frozenset(a for a in (exclude_app_ids or ()) if a)
    limited = limits_rows(filters)
    row_limit = row_limit_key(filters) if limited else ()
    if strict and not scope:
        return EntityAccessContext(
            org_id=org_id,
            user_key="",
            app_level_app_ids=frozenset(),
            record_level_app_ids=frozenset(),
            record_group_ids=frozenset(),
            app_names={},
            # A selection the user can read none of leaves no source; it is
            # still a limit, so an empty answer says it searched only that.
            row_scopes=(SelectionScope(),) if limited else (),
            declared_limit=("no sources", row_limit),
        )

    async def read() -> EntityAccessContext:
        context = await _load_access_context(graph_provider, org_id, user_id, scope, excluded)
        if limited:
            context = replace(context, row_scopes=await _row_scopes(graph_provider, context, filters))
        return replace(context, declared_limit=(scope, tuple(sorted(excluded)), row_limit))

    return await call_memo(("entity_access_context", org_id, user_id, scope, excluded, row_limit), read)


async def _load_access_context(
    graph_provider: "IGraphDBProvider",
    org_id: str,
    user_id: str,
    scope: tuple[str, ...],
    excluded: frozenset[str],
) -> EntityAccessContext:
    try:
        raw = await graph_provider.get_entity_access_context(
            user_id, org_id, list(scope) or None, exclude_app_ids=excluded,
        )
    except Exception as exc:
        raise EntityAccessError("Could not resolve the user's entity access") from exc
    if not raw:
        raise EntityAccessError("User not found")
    user_key = raw.get("user_key")
    if not user_key:
        raise EntityAccessError("User has no graph key")

    app_level: set[str] = set()
    record_level: set[str] = set()
    app_names: dict[str, str] = {}
    app_types: dict[str, str] = {}
    skipping: set[str] = set()
    for app in raw.get("apps") or []:
        app_id = app.get("id")
        if not app_id:
            continue
        app_names[app_id] = app.get("name") or app.get("type") or app_id
        app_types[app_id] = str(app.get("type") or "")
        if app.get("appMessagesSkipped") is True:
            skipping.add(app_id)
        if app_opens(app):
            app_level.add(app_id)
        else:
            record_level.add(app_id)
    by_record: set[str] = set()
    for app in raw.get("apps_by_record") or []:
        app_id = app.get("id")
        if not app_id or app_id in app_level or app_id in record_level:
            continue
        by_record.add(app_id)
        app_types[app_id] = str(app.get("type") or "")
        if app.get("name"):
            app_names[app_id] = app["name"]
        if app.get("appMessagesSkipped") is True:
            skipping.add(app_id)
    # Read from the store with the apps: the link rule decides each listed record's link by its app.
    remember_app_types({app_id: t for app_id, t in app_types.items() if t})

    return EntityAccessContext(
        org_id=org_id,
        user_key=user_key,
        app_level_app_ids=frozenset(app_level),
        record_level_app_ids=frozenset(record_level),
        record_group_ids=frozenset(r for r in raw.get("record_group_ids") or [] if r),
        app_names=app_names,
        app_types=app_types,
        apps_skipping_app_messages=frozenset(skipping),
        by_record_app_ids=frozenset(by_record),
        left_out=raw.get("left_out") is True,
    )


async def _row_scopes(
    graph_provider: "IGraphDBProvider", context: EntityAccessContext, filters: Mapping[str, Any] | None,
) -> tuple[RowScope, ...]:
    try:
        _, scopes = await resolve_request_scopes(graph_provider, context.user_key, context.org_id, filters)
    except PermissionVerificationUnavailableError as exc:
        raise EntityAccessError("Could not resolve the conversation's selected sources") from exc
    if not scopes:
        # A limit that resolves to no scope admits nothing; never read it as "no limit".
        return (SelectionScope(),)
    # A whole-app bound (a saved agent's whole sources) repeats what the
    # sources already limit; only scopes that cut into an app narrow anything.
    return tuple(
        scope for scope in scopes
        if not isinstance(scope, SelectionScope)
        or scope.groups or scope.records or not context.app_ids | context.by_record_app_ids <= scope.app_ids
    )


async def _fetch_permitted(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    refs: list[dict[str, Any]],
    *,
    record_types: list[str] | None,
    limit_per_entity: int,
    offset: int,
    window: int,
    deadline: float,
    any_order: bool = False,
    listed: bool = False,
) -> dict[tuple[str, str], PermittedEntityRows]:
    """The first ``limit_per_entity`` rows the access check admits in one
    candidate window per ref (``any_order``: the store's first ``window``
    candidates, unsorted, from offset 0). The query only pages: it is given every
    connector of the refs, so each window comes back whole and in order, and
    one ``check_access`` decides all of its rows."""
    found = await _candidate_windows(
        graph_provider, context, refs, record_types=record_types, offset=offset, window=window, deadline=deadline,
        any_order=any_order, listed=listed,
    )
    return await _admit_windows(graph_provider, context, found, limit_per_entity=limit_per_entity)


async def _candidate_windows(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    refs: list[dict[str, Any]],
    *,
    record_types: list[str] | None,
    offset: int,
    window: int,
    deadline: float,
    any_order: bool = False,
    by_key: bool = False,
    listed: bool = False,
) -> dict[tuple[str, str], PermittedEntityRows]:
    """One candidate window per ref, not yet access-checked (``by_key``: the next ``window`` in record id order after
    each ref's ``after``)."""
    timeout = max(0.0, deadline - time.monotonic()) + SERVER_TIMEOUT_GRACE_SECONDS
    try:
        found = await graph_provider.get_permitted_entity_records(
            refs,
            context.org_id,
            context.user_key,
            app_level_connector_ids=sorted({c for ref in refs for c in ref.get("connectorIds") or ()}),
            record_types=record_types,
            within=candidate_filters(context.row_scopes),
            limit_per_entity=window,
            offset=offset,
            window=window,
            timeout_seconds=timeout,
            **({"any_order": True} if any_order else {}),
            **({"by_key": True} if by_key else {}),
            **({"listed": True} if listed else {}),
            **({"time_range": dict(context.time_range)} if context.time_range else {}),
        )
    except Exception as exc:
        raise EntityAccessError("Entity record lookup failed") from exc
    for (entity_type, entity_id), rows in found.items():
        # A row's index is its position in the window only when none is missing.
        if len(rows) != rows.window_size:
            raise EntityAccessError(
                f"Entity record lookup returned {len(rows)} of {rows.window_size} candidates "
                f"for {entity_type}/{entity_id}"
            )
    return found


async def _admit_windows(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    found: dict[tuple[str, str], PermittedEntityRows],
    *,
    limit_per_entity: int,
) -> dict[tuple[str, str], PermittedEntityRows]:
    """The rows of each candidate window the access check admits, first ``limit_per_entity`` kept."""
    admitted = await admitted_node_ids(
        graph_provider, context, (str(row.get("_key") or "") for rows in found.values() for row in rows),
    )
    return {
        entity: PermittedEntityRows.from_window(
            ({"pos": pos, "row": row} for pos, row in enumerate(rows) if str(row.get("_key")) in admitted),
            limit=max(1, limit_per_entity),
            window_size=rows.window_size,
            capped=rows.capped,
        )
        for entity, rows in found.items()
    }


async def admitted_node_ids(
    graph_provider: "IGraphDBProvider", context: EntityAccessContext, node_ids: Iterable[str],
) -> frozenset[str]:
    """The ids among ``node_ids`` the batch access check admits, inside the
    turn's limit when it has one. Every record the entity tools use passes here."""
    ids = sorted({node_id for node_id in node_ids if node_id})
    if not ids:
        return frozenset()
    try:
        access = await _user_access(graph_provider, context)
        check = await graph_provider.check_access(
            context.user_key, context.org_id, node_ids=ids, access=access,
            scopes=context.row_scopes,
        )
        return frozenset(check.node_ids_in_scope if context.row_scopes else check.node_ids)
    except Exception as exc:
        raise EntityAccessError("Entity access check failed") from exc


# Only this module holds it, so only ``admit`` and ``AdmittedIds.for_system_job`` can build an ``AdmittedIds``.
_MINT = object()


@dataclass(frozen=True)
class AdmittedIds:
    """Record ids the access check admitted for one asker in one org: the proof a
    read of record facts (field values, names, people, links) takes instead of
    bare ids, so no fact is read for a record the check has not admitted. Built
    only by ``admit`` and, for a job with no asker, ``for_system_job``."""

    org_id: str
    user_key: str | None  # None: a system job, no asker
    ids: tuple[str, ...]
    _mint: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint is not _MINT:
            raise TypeError("AdmittedIds is built only by admit() or AdmittedIds.for_system_job()")

    @classmethod
    def for_system_job(cls, org_id: str, ids: Iterable[str]) -> AdmittedIds:
        """For a job that reads records with no asker (the record index backfill), never for a request.
        A static guard keeps its callers to an allowlist."""
        return cls(org_id, None, tuple(dict.fromkeys(i for i in ids if i)), _MINT)

    def restrict(self, ids: Iterable[str]) -> AdmittedIds:
        """The ids of ``ids`` this proof admits, in that order: narrowing a proof keeps it one."""
        held = set(self.ids)
        return replace(self, ids=tuple(dict.fromkeys(i for i in ids if i in held)))

    def merged(self, other: AdmittedIds) -> AdmittedIds:
        """Both proofs' ids; both must be for the same asker in the same org."""
        if (other.org_id, other.user_key) != (self.org_id, self.user_key):
            raise ValueError("admitted ids of another asker or org")
        return replace(self, ids=tuple(dict.fromkeys((*self.ids, *other.ids))))

    def check_org(self, org_id: str) -> None:
        """Raises unless these ids were admitted in ``org_id``."""
        if self.org_id != org_id:
            raise ValueError("admitted ids are for another org")


async def admit(
    graph_provider: "IGraphDBProvider", context: EntityAccessContext, ids: Iterable[str],
) -> AdmittedIds:
    """The ids among ``ids`` the access check admits (``admitted_node_ids``, same
    errors), in their order, as the proof a record fact read takes."""
    wanted = [i for i in dict.fromkeys(ids) if i]
    admitted = await admitted_node_ids(graph_provider, context, wanted) if wanted else frozenset()
    return AdmittedIds(context.org_id, context.user_key, tuple(i for i in wanted if i in admitted), _MINT)


# The loop holds tasks weakly: a grants read is held here until it ends, also after its context let it go.
_ACCESS_READS: set[asyncio.Task] = set()


def _join_grants_read(graph_provider: "IGraphDBProvider", context: EntityAccessContext) -> asyncio.Task:
    """The context's one grants read, started when there is none or the last one failed or was stopped
    (decided here, when joining, so nobody joins a read that already failed). The caller counts as
    needing it until ``_leave_grants_read``. The statement is bounded by ``ACCESS_RESOLVE_CAP_SECONDS``
    in the store. Searches of one context run at once: entity linking searches every mention on one."""
    resolved = context._resolved_access
    task = resolved.get("read")
    if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
        task = spawn_in_request(graph_provider.get_knowledge_hub_access_v3(
            context.user_key, context.org_id, timeout=ACCESS_RESOLVE_CAP_SECONDS,
        ))
        _ACCESS_READS.add(task)
        task.add_done_callback(_ACCESS_READS.discard)
        # A failure nobody waited for is retrieved, so it is not logged as lost.
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        resolved["read"], resolved["users"] = task, 0
    resolved["users"] += 1
    return task


def _leave_grants_read(context: EntityAccessContext, task: asyncio.Task) -> None:
    """The caller no longer needs ``task``. The last one to leave a read still running detaches it from
    the context, then stops it; a read that finished stays for the next check."""
    resolved = context._resolved_access
    if resolved.get("read") is not task:      # replaced since: it failed or was stopped
        return
    resolved["users"] -= 1
    if resolved["users"] == 0 and not task.done():
        del resolved["read"]
        task.cancel()


@dataclass
class _Grants:
    """The grants read a search started or joined, awaited when an access decision first needs it, at most
    ``ACCESS_RESOLVE_CAP_SECONDS``. ``waited`` is not charged to the search's deadline. Held here, so the
    search sees its own read fail even after the context dropped it for the next check."""

    read: asyncio.Task | None
    waited: float = 0.0
    _awaited: bool = False

    @property
    def pending(self) -> bool:
        """Whether an access decision still has to wait for the read."""
        return self.read is not None and not self._awaited

    async def ready(self) -> None:
        if not self.pending:
            return
        self._awaited = True
        started = time.monotonic()
        try:
            await asyncio.wait_for(asyncio.shield(self.read), ACCESS_RESOLVE_CAP_SECONDS)
        except TimeoutError as exc:
            raise EntitySearchTimedOut(
                "Entity search timed out before it could check the matches the user may reach"
            ) from exc
        except Exception as exc:
            raise EntityAccessError("Entity access check failed") from exc
        finally:
            self.waited = time.monotonic() - started


async def _user_access(
    graph_provider: "IGraphDBProvider", context: EntityAccessContext, timeout: float | None = None,
) -> Any:  # noqa: ANN401 - the provider's access object
    """The user's grants, read once per context: the context's read when one is running or succeeded,
    else a read of the caller's own, bounded by ``timeout`` when given."""
    resolved = context._resolved_access
    if "access" in resolved:
        return resolved["access"]
    task = resolved.get("read")
    if task is not None and not task.done():
        task = _join_grants_read(graph_provider, context)
        try:
            # Shielded: this wait cut short leaves the read to the others that need it.
            access = await asyncio.wait_for(asyncio.shield(task), timeout)
        finally:
            _leave_grants_read(context, task)
    elif task is not None and not task.cancelled() and task.exception() is None:
        access = task.result()
    elif timeout is None:
        access = await graph_provider.get_knowledge_hub_access_v3(context.user_key, context.org_id)
    else:      # bounded in the store and here, as the context's read is
        access = await asyncio.wait_for(
            graph_provider.get_knowledge_hub_access_v3(context.user_key, context.org_id, timeout=timeout), timeout,
        )
    resolved["access"] = access
    return access


async def _run_probes(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    probes: list[_Probe],
    deadline: float,
    grants: _Grants | None = None,
) -> tuple[int, bool]:
    """Find permitted records for every probe in rounds, one candidate query
    and one access check per round, each walking a wider window of the newest
    candidates, until each probe is decided or exhausted, or the deadline
    passes. Returns the rounds run and whether the deadline cut them short; an
    undecided probe is then left out, never guessed.

    A record group the user reaches is first asked of the access check: an
    admitted one is kept without records, a refused one is probed like any
    other entity. The wait for ``grants`` is not charged to ``deadline``."""
    grants = grants or _Grants(None)

    def until() -> float:
        return deadline + grants.waited

    reachable = [
        p for p in probes
        if p.entity_type == RECORD_GROUP_ENTITY_TYPE and p.entity_id in context.record_group_ids
    ]
    if reachable:
        await grants.ready()
        try:
            admitted = await _within(
                until(), admitted_node_ids(graph_provider, context, (p.entity_id for p in reachable)),
            )
        except TimeoutError:
            return 0, True
        for probe in reachable:
            probe.admitted = probe.entity_id in admitted
    rounds = 0
    timed_out = False
    for round_index, planned_window in enumerate(PROBE_WINDOWS):
        pending = [
            p for p in probes
            if p.connector_ids and not p.exhausted
            and (round_index == 0 or not _is_kept(p))
        ]
        if not pending:
            break
        if time.monotonic() >= until():
            timed_out = True
            break
        rounds += 1
        window = max(1, min(planned_window, PROBE_ROUND_BUDGET // len(pending)))
        # Undecided probes have walked the same windows so far, so one offset
        # serves them all.
        offset = pending[0].walked
        # One timer for the round's query and access check, as when they were one call; it is paused while
        # the round waits for the grants, so that wait is not charged to it.
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout_at(loop.time() + max(0.0, until() - time.monotonic())) as timer:
                found = await _candidate_windows(
                    graph_provider,
                    context,
                    [{"id": p.entity_id, "type": p.entity_type, "connectorIds": p.connector_ids} for p in pending],
                    record_types=None,
                    offset=offset,
                    window=window,
                    deadline=until(),
                )
                # an entity with no candidates needs no grants
                if grants.pending and any(len(rows) for rows in found.values()):
                    left = (timer.when() or loop.time()) - loop.time()
                    if left <= 0:      # the round's time is spent: it ends undecided, without waiting for grants
                        raise TimeoutError
                    timer.reschedule(None)
                    await grants.ready()
                    timer.reschedule(loop.time() + max(0.0, left))
                by_entity = await _admit_windows(
                    graph_provider, context, found, limit_per_entity=PREVIEW_RECORD_COUNT + 1,
                )
        except TimeoutError:
            timed_out = True
            break
        for probe in pending:
            rows = _rows_for(by_entity, probe.entity_type, probe.entity_id)
            probe.permitted.extend(rows)
            probe.walked += rows.examined
            probe.exhausted = rows.window_size < window and rows.examined >= rows.window_size
            probe.capped = probe.capped or rows.capped
    for probe in probes:
        if not probe.connector_ids:
            probe.exhausted = True
    return rounds, timed_out


async def _all_or_none(*awaitables: Coroutine[Any, Any, object]) -> None:
    """Await them together; when one fails, the others are cancelled, not left running."""
    tasks = [spawn_in_request(awaitable) for awaitable in awaitables]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        raise


async def _within(deadline: float, awaitable: Awaitable[_T]) -> _T:
    """Await ``awaitable``, giving up (TimeoutError) when ``deadline`` passes."""
    return await asyncio.wait_for(awaitable, timeout=max(0.0, deadline - time.monotonic()))


def _rows_for(
    by_entity: dict[tuple[str, str], PermittedEntityRows], entity_type: str, entity_id: str,
) -> PermittedEntityRows:
    # Not ``.get(...) or ...``: an empty window is falsy, and swapping it for a
    # fresh one would lose its size and ``capped``.
    rows = by_entity.get((entity_type, entity_id))
    return rows if rows is not None else PermittedEntityRows()


def _is_kept(probe: _Probe) -> bool:
    return probe.admitted or bool(probe.permitted)


@dataclass(frozen=True)
class PermittedEntity:
    """An entity with at least one record the user can read: the readable rows
    found (newest first, at most ``PREVIEW_RECORD_COUNT + 1``) and whether more
    may exist."""

    entity_id: str
    entity_type: str
    records: list[dict[str, Any]]
    more_records: bool


@dataclass(frozen=True)
class EntityProbe:
    permitted: dict[str, PermittedEntity]
    """By entity id; an entity not here has no record this user can read, or
    the deadline passed before one was found. The two look the same."""
    timed_out: bool


async def probe_permitted_entities(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    entities: list[tuple[str, str]],
    *,
    deadline_seconds: float = SEARCH_DEADLINE_SECONDS,
) -> EntityProbe:
    """Which of ``(entity_id, entity_type)`` the user can reach through a readable
    record, in the same probe rounds ``search_entities_for_user`` runs. For
    callers that found the entities themselves (by id or key) and must not show,
    count or reason over one before this says it is readable."""
    probes = [
        _Probe(hit={}, entity_id=entity_id, entity_type=entity_type,
               connector_ids=context.connector_scope(entity_type, entity_id))
        for entity_id, entity_type in dict.fromkeys(entities)
        if entity_id and entity_type in SEARCHABLE_ENTITY_TYPES
    ]
    if not probes:
        return EntityProbe(permitted={}, timed_out=False)
    _, timed_out = await _run_probes(
        graph_provider, context, probes, time.monotonic() + max(0.0, deadline_seconds),
    )
    permitted = {
        probe.entity_id: PermittedEntity(
            entity_id=probe.entity_id,
            entity_type=probe.entity_type,
            records=list(probe.permitted[: PREVIEW_RECORD_COUNT + 1]),
            more_records=len(probe.permitted) > PREVIEW_RECORD_COUNT or not probe.exhausted or probe.capped,
        )
        for probe in probes
        if _is_kept(probe)
    }
    return EntityProbe(permitted=permitted, timed_out=timed_out)


def _search_passes(context: EntityAccessContext) -> list[tuple[str, frozenset[str], frozenset[str], bool]]:
    passes: list[tuple[str, frozenset[str], frozenset[str], bool]] = []
    selected = context.limited_group_ids
    if selected and len(selected) <= MAX_RG_FILTER_IDS:
        # Points of the groups the limit names first: the rest of their apps
        # would otherwise fill the overfetch with hits the limit then refuses.
        passes.append(("selection", selected, frozenset(), False))
    rg_ids = (
        context.record_group_ids
        if len(context.record_group_ids) <= MAX_RG_FILTER_IDS
        else frozenset()
    )
    if rg_ids or context.app_level_app_ids:
        passes.append(("precise", rg_ids, context.app_level_app_ids, False))
    if context.record_level_app_ids:
        passes.append(("record_level", frozenset(), context.record_level_app_ids, False))
    if context.app_ids:
        # Catches entities whose stored membership is empty, partial or in the
        # legacy nested layout; every hit is still checked against the graph.
        passes.append(("org_wide", frozenset(), frozenset(), True))
    return passes


@dataclass(frozen=True)
class _KindPlan:
    """How a search for kinds runs: the asked kinds in order, each app's
    rules for them, and the vector requests that find their candidates."""

    kinds: tuple[str, ...]
    rules: Mapping[str, tuple[KindRule, ...]]
    requests: tuple[EntityFacetRequest, ...]
    # Apps whose points do not all carry facets yet: their kinds are searched unfiltered.
    pending_apps: frozenset[str] = frozenset()

    @property
    def pending_requests(self) -> frozenset[int]:
        """The positions in ``requests`` of the unfiltered requests of pending apps."""
        return frozenset(i for i, request in enumerate(self.requests) if not request.facets)


def kind_rules_of(context: EntityAccessContext) -> dict[str, tuple[KindRule, ...]]:
    """The kinds the domain packs declare in each app the user reaches, by app id; empty without packs."""
    registry = pack_registry()
    if not registry.packs():
        return {}
    return {
        app_id: found
        for app_id in sorted(context.app_ids)
        if (found := tuple(registry.kinds(context.org_id, context.app_types.get(app_id, ""), app_id)))
    }


def kind_names(rules: Mapping[str, tuple[KindRule, ...]]) -> tuple[str, ...]:
    """Every kind ``rules`` declare, sorted."""
    return tuple(sorted({r.kind for found in rules.values() for r in found}))


async def _kind_plan(
    graph_provider: "IGraphDBProvider", context: EntityAccessContext, app_rules: Mapping[str, tuple[KindRule, ...]],
    kinds: tuple[str, ...], allowed: frozenset[str],
) -> _KindPlan:
    """The requests for ``kinds`` across the apps the user reaches. The apps
    whose facet backfill is done get requests that filter on facets; the apps
    still pending (or whose backfill gave up) get one request of every point
    of the type, scoped to them, where the graph row of each hit decides. That
    finds the same entities, only from fewer candidates, and only for those
    apps: one app's backfill never takes the filter away from the others."""
    rules = {
        app_id: found
        for app_id, declared in app_rules.items()
        if (found := tuple(r for r in declared if r.kind in kinds))
    }
    record_apps = {a for a, found in rules.items() if any(r.record_types or r.item_types for r in found)}
    group_apps = {a for a, found in rules.items() if any(r.group_types for r in found)}
    if RECORD_ENTITY_TYPE not in allowed:
        record_apps = set()
    if RECORD_GROUP_ENTITY_TYPE not in allowed:
        group_apps = set()
    pending = frozenset()
    if record_apps or group_apps:
        try:
            docs = await graph_provider.get_nodes_by_field_in(
                CollectionNames.APPS.value, "id", sorted(record_apps | group_apps),
                return_fields=["id", EntityFacetsState.STATE, EntityFacetsState.EXHAUSTED], raise_on_error=True,
            )
        except Exception as exc:
            raise EntityAccessError("Could not read which apps carry entity facets") from exc
        done = {str(d.get("id") or d.get("_key")) for d in docs or [] if facets_complete(d)}
        pending = frozenset((record_apps | group_apps) - done)
    requests: list[EntityFacetRequest] = []
    # One request per set of apps whose rules give the same types: a type one app maps a kind to must not fill the
    # bounded candidates with another app's points of that type, which no rule of theirs makes the kind.
    for (record_types, item_types), apps in _apps_by_types(rules, record_apps - pending, "record_types", "item_types"):
        if record_types:
            requests.append(EntityFacetRequest(RECORD_ENTITY_TYPE, (("recordType", record_types),), apps))
        if item_types:
            requests.append(EntityFacetRequest(RECORD_ENTITY_TYPE, (("itemType", item_types),), apps))
    if record_apps & pending:
        requests.append(EntityFacetRequest(RECORD_ENTITY_TYPE, (), frozenset(record_apps & pending)))
    for (group_types,), apps in _apps_by_types(rules, group_apps - pending, "group_types"):
        requests.append(EntityFacetRequest(RECORD_GROUP_ENTITY_TYPE, (("groupType", group_types),), apps))
    if group_apps & pending:
        requests.append(EntityFacetRequest(RECORD_GROUP_ENTITY_TYPE, (), frozenset(group_apps & pending)))
    return _KindPlan(kinds, rules, tuple(requests), pending)


def _apps_by_types(
    rules: Mapping[str, tuple[KindRule, ...]], apps: set[str], *fields: str,
) -> list[tuple[tuple[tuple[str, ...], ...], frozenset[str]]]:
    """``apps`` grouped by the types their rules give in each of ``fields`` (``record_types``, ...), sorted."""
    grouped: dict[tuple[tuple[str, ...], ...], set[str]] = {}
    for app_id in apps:
        key = tuple(tuple(sorted({t for r in rules[app_id] for t in getattr(r, name)})) for name in fields)
        grouped.setdefault(key, set()).add(app_id)
    return [(key, frozenset(grouped[key])) for key in sorted(grouped)]


def _kind_of(
    plan: _KindPlan, app_id: object, *, record_type: object = None, item_type: object = None, group_type: object = None,
) -> str:
    """The first asked kind the app's rules give a node of these types, or ""."""
    values = {"record": facet_value(record_type), "item": facet_value(item_type), "group": facet_value(group_type)}
    for kind in plan.kinds:
        for rule in plan.rules.get(str(app_id or ""), ()):
            if rule.kind == kind and (
                (values["record"] and values["record"] in rule.record_types)
                or (values["item"] and values["item"] in rule.item_types)
                or (values["group"] and values["group"] in rule.group_types)
            ):
                return kind
    return ""


def _asks_item_types(plan: _KindPlan, app_id: object) -> bool:
    """Whether an asked kind is held, in this app, by ticket item types."""
    return any(r.item_types for r in plan.rules.get(str(app_id or ""), ()) if r.kind in plan.kinds)


async def _kinds_of_probes(
    graph_provider: "IGraphDBProvider", plan: _KindPlan, probes: list[_Probe],
) -> dict[tuple[str, str], tuple[str, str]]:
    """``(kind, app id)`` of each record and record group probe, from its
    graph node: the record row the probe read (and its Ticket node's item
    type), or the group node. A probe of no asked kind is left out."""
    kinds: dict[tuple[str, str], tuple[str, str]] = {}
    typed: list[tuple[_Probe, dict[str, Any]]] = []
    for probe in probes:
        if probe.entity_type != RECORD_ENTITY_TYPE or not probe.permitted:
            continue
        row = probe.permitted[0]
        kind = _kind_of(plan, row.get("connectorId"), record_type=row.get("recordType"))
        if kind:
            kinds[(probe.entity_type, probe.entity_id)] = (kind, str(row.get("connectorId") or ""))
        elif has_item_type(row.get("recordType")) and _asks_item_types(plan, row.get("connectorId")):
            typed.append((probe, row))
    groups = [p.entity_id for p in probes if p.entity_type == RECORD_GROUP_ENTITY_TYPE]
    try:
        item_types = await item_types_of(graph_provider, (p.entity_id for p, _ in typed)) if typed else {}
        group_rows = await graph_provider.get_nodes_by_field_in(
            CollectionNames.RECORD_GROUPS.value, "id", sorted(set(groups)),
            return_fields=["id", "groupType", "connectorId"], raise_on_error=True,
        ) if groups else []
    except Exception as exc:
        raise EntityAccessError("Could not read the kinds of the entities found") from exc
    for probe, row in typed:
        kind = _kind_of(plan, row.get("connectorId"), item_type=item_types.get(probe.entity_id))
        if kind:
            kinds[(probe.entity_type, probe.entity_id)] = (kind, str(row.get("connectorId") or ""))
    for row in group_rows or []:
        group_id = str(row.get("id") or row.get("_key") or "")
        kind = _kind_of(plan, row.get("connectorId"), group_type=row.get("groupType"))
        if kind and group_id:
            kinds[(RECORD_GROUP_ENTITY_TYPE, group_id)] = (kind, str(row.get("connectorId") or ""))
    return kinds


async def search_entities_for_user(
    entity_vector_store: "EntityVectorStore",
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    query: str,
    *,
    entity_types: list[str] | None = None,
    kinds: list[str] | None = None,
    custom_kinds: list[str] | None = None,
    top_k: int = 10,
    include_named: bool = True,
    allowed_types: frozenset[str] = SEARCHABLE_ENTITY_TYPES,
) -> EntitySearchHits:
    """Vector search in widening passes, keeping only entities the graph
    confirms the user can reach, best score first.

    Every pass goes to the vector DB in one request. The hits are
    de-duplicated in pass order and the union is probed together, so a call
    costs one vector request, one access check for its record-group hits and
    at most ``len(PROBE_WINDOWS)`` rounds of one candidate query and one
    access check, then naming rounds of the same shape for taxonomy hits no
    readable record spells yet, all within ``SEARCH_DEADLINE_SECONDS``, extended
    so the probes get at least ``PROBE_MIN_SECONDS`` after the vector request.

    Only entities the access check confirmed are returned; time running out
    never lets an unchecked one through.

    What the caller learns of a cut-short search depends on timing alone,
    never on what the access check refused. A match is *unchecked* when the
    deadline passed before one window of its candidates (or, for a record
    group the user reaches, its own access check) was decided; the vector
    search returns nearest neighbours with no score floor, so any query has
    matches and an unchecked one says nothing about what exists. Unchecked
    matches, or a confirmed entity left unnamed, mark the hits
    ``incomplete``, and with nothing confirmed raise ``EntitySearchTimedOut``:
    "no match" would be a guess. A match whose candidates were checked and
    refused answers exactly as no match, even when later rounds did not
    finish: flagging it would tell the caller that an entity they cannot
    read matched.

    Only ``allowed_types`` are searched or returned (named entities also
    only with ``include_named``); asked-for types outside them are dropped,
    and nothing is searched when none is left.

    ``custom_kinds`` also find the records and record groups the domain
    packs say are of those kinds in the apps the user reaches, each
    confirmed from its graph node (``EntityHit.custom_kind``); with no
    ``entity_types`` they are all that is searched.
    """
    allowed = allowed_types & SEARCHABLE_ENTITY_TYPES
    if not include_named:
        allowed -= {NAMED_ENTITY_TYPE}
    include_named = NAMED_ENTITY_TYPE in allowed
    kind_rules = kind_rules_of(context) if custom_kinds else {}
    declared_kinds = kind_names(kind_rules)
    asked_kinds = tuple(dict.fromkeys(k for k in custom_kinds or () if k in declared_kinds))
    if entity_types:
        entity_types = [t for t in entity_types if t in allowed]
        if not entity_types and not asked_kinds:
            return EntitySearchHits()
    elif asked_kinds:
        entity_types = None
    elif allowed - {NAMED_ENTITY_TYPE} != SEARCHABLE_ENTITY_TYPES - {NAMED_ENTITY_TYPE}:
        # "Every type" would let the left-out types take candidate slots.
        entity_types = sorted(allowed)
    started = time.monotonic()
    deadline = started + SEARCH_DEADLINE_SECONDS
    fetch_k = min(max(top_k * OVERFETCH_FACTOR, OVERFETCH_MIN), OVERFETCH_CAP)
    passes = _search_passes(context)
    if not passes or time.monotonic() >= deadline:
        return EntitySearchHits()
    plan = await _kind_plan(graph_provider, context, kind_rules, asked_kinds, allowed) if asked_kinds else None
    if plan is not None and not plan.requests and not entity_types:
        return EntitySearchHits()
    read = None if "access" in context._resolved_access else _join_grants_read(graph_provider, context)
    grants = _Grants(read)
    try:
        try:
            per_pass = await entity_vector_store.search_entities_passes(
                query,
                context.org_id,
                [EntitySearchPass(rg_ids, connector_ids, org_wide) for _, rg_ids, connector_ids, org_wide in passes],
                entity_types=entity_types or None,
                kinds=kinds,
                top_k=fetch_k,
                include_named=include_named,
                facet_requests=list(plan.requests) if plan is not None else None,
            )
        except Exception as exc:
            raise EntityAccessError("Entity vector search failed") from exc

        seen: set[tuple[str, str]] = set()
        probes: list[_Probe] = []
        stats: list[str] = []
        over_cap = False
        for (pass_name, *_), hits in zip(passes, per_pass):
            added = 0
            for hit in hits:
                entity_id = hit.get("entityId")
                entity_type = hit.get("entityType")
                if not entity_id or entity_type not in allowed:
                    continue
                if (entity_type, entity_id) in seen:
                    continue
                if len(probes) >= MAX_EVALUATED_HITS:
                    over_cap = True
                    continue
                seen.add((entity_type, entity_id))
                added += 1
                probes.append(_Probe(
                    hit=hit,
                    entity_id=entity_id,
                    entity_type=entity_type,
                    connector_ids=context.connector_scope(entity_type, entity_id),
                ))
            stats.append(f"{pass_name}=hits:{len(hits)},new:{added}")

        deadline = max(deadline, time.monotonic() + PROBE_MIN_SECONDS)
        rounds, timed_out = (
            await _run_probes(graph_provider, context, probes, deadline, grants) if probes else (0, False)
        )
        deadline += grants.waited      # not charged to the search
        kept_probes = [probe for probe in probes if _is_kept(probe)]
        found_kinds: dict[tuple[str, str], tuple[str, str]] = {}
        if plan is not None:
            try:
                found_kinds = await _within(
                    max(deadline, time.monotonic() + NAME_LOOKUP_MIN_SECONDS),
                    _kinds_of_probes(graph_provider, plan, kept_probes),
                )
            except TimeoutError as exc:
                raise EntitySearchTimedOut(
                    "Entity search timed out before confirming the kinds of its matches"
                ) from exc
            plain = set(entity_types or ())
            kept_probes = [
                p for p in kept_probes if p.entity_type in plain or (p.entity_type, p.entity_id) in found_kinds
            ]
        kept_probes, members_timed_out = await _without_addresses_as_names(
            graph_provider, context.org_id, kept_probes, max(deadline, time.monotonic() + NAME_LOOKUP_MIN_SECONDS),
        )
        shown_names, naming_timed_out = await _names_from_permitted_records(
            graph_provider, context, kept_probes, deadline,
        )
        kept = [
            EntityHit(
                entity_id=probe.entity_id,
                entity_type=probe.entity_type,
                name=shown_names[(probe.entity_type, probe.entity_id)],
                score=float(probe.hit.get("score") or 0.0),
                records=probe.permitted[:PREVIEW_RECORD_COUNT],
                more_records=(
                    len(probe.permitted) > PREVIEW_RECORD_COUNT
                    or not probe.exhausted
                    or probe.capped
                ),
                filter_name=_stored_name(probe),
                kind=str(probe.hit.get("kind") or ""),
                custom_kind=found_kinds.get((probe.entity_type, probe.entity_id), ("", ""))[0],
                custom_kind_app_id=found_kinds.get((probe.entity_type, probe.entity_id), ("", ""))[1],
                named_by=probe.named_by,
                **_record_indexing(probe),
            )
            for probe in kept_probes
            if (probe.entity_type, probe.entity_id) in shown_names
        ]
        kept.sort(key=lambda h: h.score, reverse=True)
        kept = await _one_hit_per_person(graph_provider, context, kept)
        undecided = [p for p in probes if not _is_kept(p) and not p.exhausted] if timed_out else []
        # Only these may change the answer: an undecided match that was walked had
        # its candidates refused, and must read as no match (see the docstring).
        unchecked = sum(1 for p in undecided if p.walked == 0)
        # Only an unfiltered request of a pending app can have left an entity of the kind unchecked, when it came back
        # full or when the probe cap cut its candidates; a filtered request holds only points of the kind, and one that
        # was neither full nor cut had every point it returned checked.
        preparing = plan is not None and (
            any(plan.pending_requests & getattr(hits, "full_facet_requests", frozenset()) for hits in per_pass)
            or (over_cap and bool(plan.pending_requests))
        )
        logger.info(
            "entity search org=%s passes=[%s] evaluated=%d rounds=%d kept=%d deadline_hit=%s "
            "undecided=%d unchecked=%d naming_timed_out=%s custom_kinds=%s facets_pending_apps=%d "
            "facets_pending_full=%s latency_ms=%d",
            context.org_id, "; ".join(stats), len(probes), rounds, len(kept), timed_out,
            len(undecided), unchecked, naming_timed_out,
            ",".join(asked_kinds) or "-", len(plan.pending_apps) if plan is not None else 0, preparing,
            int((time.monotonic() - started) * 1000),
        )
        if not kept and (unchecked or members_timed_out or (naming_timed_out and kept_probes)):
            raise EntitySearchTimedOut("Entity search timed out before it could check the matches the user may reach")
        return EntitySearchHits(
            kept[:top_k], incomplete=bool(unchecked) or members_timed_out or naming_timed_out, preparing=preparing,
            cut=kept[top_k:],
        )
    finally:
        # Whichever way the search ends, a grants read only it still needs does not outlive it.
        if read is not None:
            _leave_grants_read(context, read)


async def _one_hit_per_person(
    graph_provider: "IGraphDBProvider", context: EntityAccessContext, hits: list[EntityHit],
) -> list[EntityHit]:
    """Person hits that are one person (``person_identity``) as one hit, in
    the best one's place, carrying every id among them and their records.
    Only ids already confirmed reachable are carried. When the lookup fails
    the hits stay as they are: separate, never dropped."""
    person_ids = [h.entity_id for h in hits if h.entity_type == PERSON_ENTITY_TYPE]
    if len(person_ids) < 2:
        return hits
    try:
        people = await people_of(graph_provider, context.org_id, person_ids)
    except Exception:
        logger.warning("entity search: person lookup failed org=%s; people left as found", context.org_id,
                       exc_info=True)
        return hits
    person_of = {i: p.key for p in people for i in p.ids}
    merged: dict[str, list[EntityHit]] = {}
    out: list[EntityHit | str] = []
    for hit in hits:
        key = person_of.get(hit.entity_id) if hit.entity_type == PERSON_ENTITY_TYPE else None
        if key is None:
            out.append(hit)
            continue
        if key not in merged:
            out.append(key)
        merged.setdefault(key, []).append(hit)

    def one(group: list[EntityHit]) -> EntityHit:
        best = group[0]
        if len(group) == 1:
            return best
        records = list({r["_key"]: r for h in group for r in h.records if r.get("_key")}.values())
        return replace(
            best,
            entity_ids=tuple(dict.fromkeys(h.entity_id for h in group)),
            records=records[:PREVIEW_RECORD_COUNT],
            more_records=len(records) > PREVIEW_RECORD_COUNT or any(h.more_records for h in group),
        )

    collapsed = [one(merged[item]) if isinstance(item, str) else item for item in out]
    logger.debug(
        "entity search org=%s person hits=%d people=%d", context.org_id, len(person_ids),
        sum(1 for item in out if isinstance(item, str)),
    )
    return collapsed


async def readable_spellings(
    graph_provider: "IGraphDBProvider", org_id: str, entity_ids: list[str], record_ids: list[str],
) -> dict[str, str]:
    """Each named entity's most frequent spelling on its mention edges in
    ``record_ids`` (records the caller can read); a tie goes to the fuller one
    ("Miguel Gallagher" over "Miguel", written on the same edge), then
    alphabetically. An entity none of them spells is left out, never given its
    stored name."""
    if not entity_ids or not record_ids:
        return {}
    return spellings_on(await graph_provider.get_named_entity_mentions_in_records(org_id, entity_ids, record_ids))


def spellings_on(rows: Iterable[dict[str, Any]]) -> dict[str, str]:
    """Each entity's most frequent spelling on the mention edges ``rows`` (of records
    the caller can read); a tie goes to the fuller one, then alphabetically."""
    counts: dict[str, dict[str, int]] = {}
    for row in rows or []:
        for spelling in row.get("extractedNames") or []:
            if isinstance(spelling, str) and spelling.strip():
                per_entity = counts.setdefault(str(row.get("entityId")), {})
                per_entity[spelling.strip()] = per_entity.get(spelling.strip(), 0) + 1
    return {
        entity_id: min(spellings.items(), key=lambda item: (-item[1], -len(item[0]), item[0]))[0]
        for entity_id, spellings in counts.items()
    }


async def readable_names(
    graph_provider: "IGraphDBProvider",
    org_id: str,
    names: Mapping[str, str],
    types: Mapping[str, str],
    record_ids: Iterable[str],
) -> dict[str, str]:
    """Names shown earlier in the run (``names``, entity id -> name) as they may be shown beside ``record_ids``,
    records the caller can read now that link the entities.

    A node named by whichever record created it (``EXTRACTED_ENTITY_TYPES``, a named entity) keeps its name only when
    one of them spells it so, takes their spelling otherwise, and is left out when none does or the lookup fails.
    Other types keep the name: a readable record links the node it belongs to."""
    shown = {i: n for i, n in names.items()
             if types.get(i) not in EXTRACTED_ENTITY_TYPES and types.get(i) != NAMED_ENTITY_TYPE}
    named = sorted(i for i in names if types.get(i) == NAMED_ENTITY_TYPE)
    extracted = {i for i in names if types.get(i) in EXTRACTED_ENTITY_TYPES}
    keys = sorted({r for r in record_ids if r})
    if not keys or not (named or extracted):
        return shown
    try:
        async with asyncio.timeout(extra_s(NAME_LOOKUP_MIN_SECONDS)):
            shown.update(await readable_spellings(graph_provider, org_id, named, keys))
            links = taxonomy_links(await graph_provider.get_record_taxonomy_links(keys)) if extracted else []
    except Exception as exc:
        # Only the name is lost: the listing stands without it.
        log_failure(logger, "entity_names.read_failed", exc, level=logging.WARNING, include_error_text=False, org_id=org_id)
        return shown
    own: dict[str, list[str]] = {}
    for link in links:
        if link.entity_id in extracted:
            own.setdefault(link.entity_id, []).extend(link.spellings)
    shown.update({i: names[i] if names[i] in spelled else spelled[0] for i, spelled in own.items() if spelled})
    return shown


def _record_indexing(probe: _Probe) -> dict[str, Any]:
    """``EntityHit``'s indexing fields from the graph row of a record hit."""
    if probe.entity_type != RECORD_ENTITY_TYPE or not probe.permitted:
        return {}
    row = probe.permitted[0]
    if "indexingStatus" not in row:
        return {}
    return {"indexing_status": row.get("indexingStatus"), "indexed": is_searchable_record(row)}


def _stored_name(probe: _Probe) -> str:
    return str(probe.hit.get("name") or probe.hit.get("canonicalName") or probe.entity_id)


async def _without_addresses_as_names(
    graph_provider: "IGraphDBProvider", org_id: str, probes: list[_Probe], deadline: float,
) -> tuple[list[_Probe], bool]:
    """``probes`` without the non-members whose point is named by an e-mail address: such a person is not listed. A
    point may have been stored that way before this rule. All of them count as non-members when the deadline passes first;
    the second value says that it did."""
    named_so = [p.entity_id for p in probes
                if p.entity_type == PERSON_ENTITY_TYPE and is_address(_stored_name(p))]
    if not named_so:
        return probes, False
    timed_out = False
    try:
        hidden = await _within(deadline, non_members(graph_provider, org_id, named_so))
    except TimeoutError:
        logger.warning("entity search org=%s: membership of %d people not read in time", org_id, len(named_so))
        hidden, timed_out = set(named_so), True
    return [p for p in probes
            if not (p.entity_type == PERSON_ENTITY_TYPE and p.entity_id in hidden and is_address(_stored_name(p)))], timed_out


async def _names_from_permitted_records(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    probes: list[_Probe],
    deadline: float,
) -> tuple[dict[tuple[str, str], str], bool]:
    """``{(entity_type, entity_id): name to show}`` for the kept probes, and
    whether the deadline left any of them unnamed.

    A category, subcategory, topic, language or named-entity node is named by
    whichever record created it, so it is shown only under a spelling of a
    record this user can read. A taxonomy node keeps its own name when one of
    them spells it exactly that way, otherwise the newest such record's; a
    named entity takes its most frequent readable spelling, as
    ``search_by_entities`` shows it.

    The readable records the probes found may all have edges that do not
    record a spelling (copies made by earlier releases), so the walk goes on
    through the entity's readable records, in windows that widen like the
    probes' and then stay at the widest, until one spells the node, they run
    out, or the search deadline passes. A node no readable record spells is
    left out, and so is one the deadline stopped; the latter is logged.
    Named entities are spelled from the records their probe already found
    (its newest few), with no further walk: every mention edge records its
    spelling. Other entity types keep their name.
    """
    shown = {
        (p.entity_type, p.entity_id): _stored_name(p)
        for p in probes
        if p.entity_type not in EXTRACTED_ENTITY_TYPES and p.entity_type != NAMED_ENTITY_TYPE
    }
    extracted = [p for p in probes if p.entity_type in EXTRACTED_ENTITY_TYPES]
    named = [p for p in probes if p.entity_type == NAMED_ENTITY_TYPE]
    named_spellings: dict[str, str] = {}
    spellings: dict[tuple[str, str], tuple[str, ...]] = {}
    looked_up: set[str] = set()

    async def _look_up(rows: Iterable[dict[str, Any]]) -> None:
        keys = sorted({r["_key"] for r in rows if r.get("_key")} - looked_up)
        if not keys:
            return
        looked_up.update(keys)
        try:
            links = taxonomy_links(await graph_provider.get_record_taxonomy_links(keys))
        except Exception as exc:
            raise EntityAccessError("Entity name lookup failed") from exc
        for link in links:
            if link.spellings:
                spellings.setdefault((link.entity_id, link.record_id), link.spellings)

    def _own(probe: _Probe) -> list[str]:
        return [
            spelling
            for row in probe.permitted
            for spelling in spellings.get((probe.entity_id, row.get("_key")), ())
        ]

    async def _spell_named() -> None:
        record_ids = sorted({r["_key"] for p in named for r in p.permitted if r.get("_key")})
        if not record_ids:
            return
        try:
            mentions = await graph_provider.get_named_entity_mentions_in_records(
                context.org_id, [p.entity_id for p in named], record_ids,
            )
        except Exception as exc:
            raise EntityAccessError("Entity name lookup failed") from exc
        named_spellings.update(spellings_on(mentions))
        for probe in named:
            name = probe.found_as or named_spellings.get(probe.entity_id)
            probe.named_by = tuple(dict.fromkeys(
                str(row["recordId"]) for row in mentions or []
                if row.get("entityId") == probe.entity_id and row.get("recordId")
                and name in [s.strip() for s in row.get("extractedNames") or [] if isinstance(s, str)]
            ))

    timed_out = named_timed_out = False
    try:
        await _within(
            max(deadline, time.monotonic() + NAME_LOOKUP_MIN_SECONDS),
            _all_or_none(_look_up(r for p in extracted for r in p.permitted), _spell_named()),
        )
    except TimeoutError:
        timed_out = named_timed_out = True
    round_index = 0
    while not timed_out:
        pending = [p for p in extracted if not _own(p) and not p.exhausted and p.connector_ids]
        if not pending:
            break
        if time.monotonic() >= deadline:
            timed_out = True
            break
        planned_window = PROBE_WINDOWS[min(round_index, len(PROBE_WINDOWS) - 1)]
        round_index += 1
        window = max(1, min(planned_window, PROBE_ROUND_BUDGET // len(pending)))
        by_offset: dict[int, list[_Probe]] = {}
        for probe in pending:
            by_offset.setdefault(probe.walked, []).append(probe)
        try:
            for offset, group in sorted(by_offset.items()):
                by_entity = await _within(deadline, _fetch_permitted(
                    graph_provider,
                    context,
                    [{"id": p.entity_id, "type": p.entity_type, "connectorIds": p.connector_ids} for p in group],
                    record_types=None,
                    limit_per_entity=window,
                    offset=offset,
                    window=window,
                    deadline=deadline,
                ))
                found: list[dict[str, Any]] = []
                for probe in group:
                    rows = _rows_for(by_entity, probe.entity_type, probe.entity_id)
                    probe.permitted.extend(rows)
                    found.extend(rows)
                    probe.walked += rows.examined
                    probe.exhausted = rows.window_size < window and rows.examined >= rows.window_size
                    probe.capped = probe.capped or rows.capped
                await _within(deadline, _look_up(found))
        except TimeoutError:
            timed_out = True
            break

    unnamed = [
        *(p for p in extracted if not _own(p) and timed_out),
        # Only a stopped lookup leaves a named entity unnamed; one that ran and found no spelling is just left out.
        *(p for p in named if p.entity_id not in named_spellings and named_timed_out),
    ]
    if unnamed:
        logger.info(
            "entity search org=%s left %d entities unnamed at the deadline after %d naming rounds",
            context.org_id, len(unnamed), round_index,
        )

    for probe in extracted:
        own = _own(probe)
        if not own:
            continue
        stored = _stored_name(probe)
        # Equal only after folding case is not enough: the stored casing may be an unreadable record's.
        name = shown[(probe.entity_type, probe.entity_id)] = stored if stored in own else own[0]
        spelled = probe.found_as or name
        probe.named_by = tuple(
            row["_key"] for row in probe.permitted if spelled in spellings.get((probe.entity_id, row.get("_key")), ())
        )
    for probe in named:
        if probe.entity_id in named_spellings:
            shown[(probe.entity_type, probe.entity_id)] = named_spellings[probe.entity_id]
    return shown, bool(unnamed)


async def list_accessible_entity_records(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    *,
    entity_id: str,
    entity_type: str,
    record_types: list[str] | None = None,
    limit: int = 20,
    offset: int = 0,
    max_scan: int = MAX_SCAN_PER_CALL,
    allowed_types: frozenset[str] = SEARCHABLE_ENTITY_TYPES,
) -> EntityRecordPage:
    """Records connected to one entity that the user can access, newest
    first, from ``offset`` in the org- and connector-scoped candidate list (a
    page's ``next_offset``). A caller's cursor is read by
    ``listing_cursor.ListingCursor``. The page carries no total (see
    ``count_accessible_entity_records``). ``capped`` is set when the
    provider's scan of the entity hit its cap (see ``EntityRecordPage``).
    An ``entity_type`` outside ``allowed_types`` is refused like an unknown one."""
    if entity_type not in SEARCHABLE_ENTITY_TYPES or entity_type not in allowed_types:
        raise ValueError(f"Unsupported entity type {entity_type!r}")
    ref: dict[str, Any] = {"id": entity_id, "type": entity_type}
    if entity_type == PERSON_ENTITY_TYPE:
        # Every node of the person; the offset counts this set, which the
        # same id resolves to again on the next page.
        try:
            nodes = await expand_person_nodes(graph_provider, context.org_id, [entity_id])
        except Exception as exc:
            raise EntityAccessError("Person lookup failed") from exc
        ref["userIds"] = [i for c, i in nodes if c == CollectionNames.USERS.value]
        ref["personIds"] = [i for c, i in nodes if c == CollectionNames.PEOPLE.value]
    return await _list_ref_records(
        graph_provider, context, ref,
        record_types=record_types, limit=limit, offset=offset, max_scan=max_scan,
    )


async def with_more_records(
    graph_provider: "IGraphDBProvider", context: EntityAccessContext, hit: EntityHit,
) -> EntityHit:
    """``hit`` with the newest ``WIDER_RECORD_COUNT`` records behind it that the user can read, and all of those that
    spell its name, for a caller that chooses among them. ``hit`` as it is when it has no more, or when they can't be
    read in time."""
    if not hit.more_records or hit.entity_type in (RECORD_ENTITY_TYPE, RECORD_GROUP_ENTITY_TYPE):
        return hit

    async def _read() -> EntityHit:
        page = await list_accessible_entity_records(
            graph_provider, context, entity_id=hit.entity_id, entity_type=hit.entity_type, limit=WIDER_RECORD_COUNT,
        )
        records = list({r["_key"]: r for r in (*page.records, *hit.records) if r.get("_key")}.values())
        probe = _Probe(
            hit={"name": hit.graph_filter_name}, entity_id=hit.entity_id, entity_type=hit.entity_type, connector_ids=[],
            # More records can make another spelling the name; the one that was found is the one shown.
            permitted=records, exhausted=True, found_as=hit.name,
        )
        await _names_from_permitted_records(
            graph_provider, context, [probe], time.monotonic() + NAME_LOOKUP_MIN_SECONDS,
        )
        return replace(hit, records=records, named_by=tuple(dict.fromkeys((*hit.named_by, *probe.named_by))))

    try:
        return await asyncio.wait_for(_read(), timeout=WIDER_SECONDS)
    except (EntityAccessError, TimeoutError):
        logger.warning("entity search org=%s: more records of a hit could not be read", context.org_id, exc_info=True)
        return hit


@dataclass(frozen=True)
class RecordCount:
    """``exact`` is False when the count stopped before the entity's last
    record (its own cap, the provider's scan cap or the deadline), so
    ``count`` is then a minimum. The ids let counts of several entities be
    joined without counting a record twice."""

    record_ids: frozenset[str]
    exact: bool

    @property
    def count(self) -> int:
        return len(self.record_ids)

    def __or__(self, other: "RecordCount") -> "RecordCount":
        return RecordCount(self.record_ids | other.record_ids, self.exact and other.exact)


async def count_accessible_entity_records(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    *,
    entity_id: str,
    entity_type: str,
    record_types: list[str] | None = None,
    offset: int = 0,
) -> RecordCount:
    """How many records connected to one entity the user can access from
    ``offset`` on, by the same access-checked scan as the listing, so no
    unreadable record counts."""
    if entity_type not in SEARCHABLE_ENTITY_TYPES:
        raise ValueError(f"Unsupported entity type {entity_type!r}")
    page = await _list_ref_records(
        graph_provider, context, {"id": entity_id, "type": entity_type},
        record_types=record_types, limit=COUNT_MAX_RECORDS, offset=offset,
        max_scan=SEARCH_SCOPE_MAX_SCAN, deadline_seconds=SEARCH_DEADLINE_SECONDS,
    )
    return RecordCount(_ids(page.records), exact=page.next_offset is None and not page.capped)


def _ids(records: Iterable[dict[str, Any]]) -> frozenset[str]:
    return frozenset(str(r["_key"]) for r in records if r.get("_key"))


async def list_accessible_person_records(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    *,
    nodes: list[tuple[str, str]],
    edge_types: Iterable[str],
    record_types: list[str] | None = None,
    limit: int = 20,
    offset: int = 0,
) -> EntityRecordPage:
    """Records linked to a person (one or more User or Person nodes of one
    email, as ``(collection, id)``) by ``edge_types`` in either direction
    that the user can access, paged and decided exactly as
    :func:`list_accessible_entity_records`. Edge types outside the
    person allow-list are dropped."""
    return await _list_ref_records(
        graph_provider, context, _person_ref(nodes, edge_types),
        record_types=record_types, limit=limit, offset=offset,
    )


def _person_ref(nodes: Iterable[tuple[str, str]], edge_types: Iterable[str]) -> dict[str, Any]:
    wanted = set(edge_types)
    out_types = [t for t in PERSON_EDGES_TO_USER if t in wanted]
    in_types = [t for t in PERSON_EDGES_FROM_USER if t in wanted]
    found = list(dict.fromkeys((c, i) for c, i in nodes if i))
    ids = [i for c, i in found if c == CollectionNames.USERS.value]
    person_ids = [i for c, i in found if c == CollectionNames.PEOPLE.value]
    if not found or not (out_types or in_types):
        raise ValueError("A person listing needs a person and at least one relation")
    return {
        # With its collection: a user and a person may share an id, and refs are told apart by this.
        "id": f"{found[0][0]}:{found[0][1]}", "type": PERSON_ENTITY_TYPE, "userIds": ids, "personIds": person_ids,
        "outTypes": out_types, "inTypes": in_types,
    }


async def first_readable_offsets(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    refs: list[dict[str, Any]],
    *,
    record_types: list[str] | None = None,
    offset: int = 0,
    deadline_seconds: float | None = None,
) -> dict[tuple[str, str], int]:
    """``{(type, id): candidate offset}`` of each ref's newest record the user
    can read at or past ``offset``, for refs shaped as the listings build them.

    All undecided refs share each round (one candidate query and one access
    check), in windows that widen like the probes' and then stay at the
    widest, until each ref has a readable record or runs out of candidates
    (the provider's scan cap included), or the deadline passes. A ref left
    out has no readable record, or the deadline stopped it first: callers
    must treat the two alike, since telling them apart says the ref has
    records the user cannot read.
    """
    probe = await probe_first_readable(
        graph_provider, context, refs, record_types=record_types, offset=offset, deadline_seconds=deadline_seconds,
    )
    return probe.found


@dataclass(frozen=True)
class ReadableProbe:
    """What :func:`probe_first_readable` decided. ``found`` as :func:`first_readable_offsets` returns it.
    ``complete`` is False when a ref was left undecided: the deadline or the round budget stopped it, or its candidates
    ran past the provider's scan cap before a readable one. An incomplete probe says nothing about the refs it left out,
    so a caller that must not let unreadable records decide an answer gives up on the whole answer instead."""

    found: dict[tuple[str, str], int]
    complete: bool


async def probe_first_readable(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    refs: list[dict[str, Any]],
    *,
    record_types: list[str] | None = None,
    offset: int = 0,
    deadline_seconds: float | None = None,
    max_rounds: int | None = None,
) -> ReadableProbe:
    """:func:`first_readable_offsets`, also saying whether every ref was decided (see :class:`ReadableProbe`).
    ``max_rounds`` bounds the candidate queries and access checks beside the deadline."""
    budget = LISTING_DEADLINE_SECONDS if deadline_seconds is None else deadline_seconds
    deadline = time.monotonic() + max(0.0, budget)
    pending: dict[tuple[str, str], dict[str, Any]] = {}
    for ref in refs:
        connector_ids = context.connector_scope(ref["type"], ref["id"])
        if connector_ids:
            pending.setdefault((ref["type"], ref["id"]), {**ref, "connectorIds": connector_ids})
    found: dict[tuple[str, str], int] = {}
    walked = max(0, offset)
    round_index = 0
    complete = True
    while pending:
        if round_index and (time.monotonic() >= deadline or (max_rounds is not None and round_index >= max_rounds)):
            break
        planned_window = PROBE_WINDOWS[min(round_index, len(PROBE_WINDOWS) - 1)]
        window = max(1, min(planned_window, PROBE_ROUND_BUDGET // len(pending)))
        try:
            by_entity = await _within(deadline, _fetch_permitted(
                graph_provider, context, list(pending.values()), record_types=record_types,
                limit_per_entity=1, offset=walked, window=window, deadline=deadline,
            ))
        except TimeoutError:
            break
        for key in list(pending):
            rows = _rows_for(by_entity, *key)
            if rows:
                found[key] = walked + rows.examined - 1
                del pending[key]
            elif rows.window_size < window:
                # Past the scan cap the candidates were a sample: none readable among them decides nothing.
                complete = complete and not rows.capped
                del pending[key]
        # Every ref still pending found nothing, so it walked the whole window.
        walked += window
        round_index += 1
    if pending:
        complete = False
        logger.info(
            "readable-record probe stopped at its budget org=%s undecided=%d rounds=%d",
            context.org_id, len(pending), round_index,
        )
    return ReadableProbe(found=found, complete=complete)


# Candidates the any-order round of ``probe_any_readable`` reads per entity at most.
ANY_ORDER_WINDOW = 20
# Candidates per entity of each round of its by-key walk; the last repeats. One round's candidates over all entities
# stay within ``PROBE_ROUND_BUDGET``.
BY_KEY_WINDOWS = (200, 1000, PROBE_ROUND_BUDGET)


async def probe_any_readable(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    refs: list[dict[str, Any]],
    *,
    record_types: list[str] | None = None,
    deadline_seconds: float,
) -> ReadableProbe:
    """Which refs link to a record the user can read: :func:`probe_first_readable`'s answer, without its newest-first
    walk where it is not needed. First one round over each ref's first candidates in whatever order the store finds
    them (``any_order``), so a ref with a readable record among them costs no more than that window however many
    records it has. Every row that round finds is decided by the same access check, so a ref is found only through a
    record the user can read, and a ref whose candidates all fit in the window (fewer came back) and none passed has
    none. Every other ref is walked in record id order (``by_key``), one window per round from where its last window
    ended, until a candidate passes or the candidates run out: no count of candidates, so no scan cap, decides a ref;
    only the deadline stops the walk (``complete`` False). Memory is one window per ref. ``found`` is used as a set
    (offsets are 0).

    The first round's candidates are the records the Knowledge listing shows, indexed or not (``listed``): a person is
    offered by the same records the listing's Author filter finds, never only by those search has indexed."""
    deadline = time.monotonic() + max(0.0, deadline_seconds)
    pending: dict[tuple[str, str], dict[str, Any]] = {}
    for ref in refs:
        connector_ids = context.connector_scope(ref["type"], ref["id"])
        if connector_ids:
            pending.setdefault((ref["type"], ref["id"]), {**ref, "connectorIds": connector_ids})
    if not pending:
        return ReadableProbe(found={}, complete=True)
    # At least 2: a window of 1 is always full, so it could never show a person's only candidate is all they have.
    window = max(2, min(ANY_ORDER_WINDOW, PROBE_ROUND_BUDGET // len(pending)))
    found: dict[tuple[str, str], int] = {}
    try:
        by_entity = await _within(deadline, _fetch_permitted(
            graph_provider, context, list(pending.values()), record_types=record_types,
            limit_per_entity=1, offset=0, window=window, deadline=deadline, any_order=True, listed=True,
        ))
    except TimeoutError:
        return ReadableProbe(found={}, complete=False)
    rest: dict[tuple[str, str], dict[str, Any]] = {}
    for key, ref in pending.items():
        rows = _rows_for(by_entity, *key)
        if rows:
            found[key] = 0
        elif rows.window_size >= window:
            rest[key] = {k: v for k, v in ref.items() if k != "after"}
    round_index = 0
    while rest:
        if time.monotonic() >= deadline:
            logger.info("readable-record walk stopped at its deadline org=%s undecided=%d rounds=%d",
                        context.org_id, len(rest), round_index)
            return ReadableProbe(found=found, complete=False)
        planned = BY_KEY_WINDOWS[min(round_index, len(BY_KEY_WINDOWS) - 1)]
        # At least 2 for the same reason as above.
        window = max(2, min(planned, PROBE_ROUND_BUDGET // len(rest)))
        try:
            candidates = await _within(deadline, _candidate_windows(
                graph_provider, context, list(rest.values()), record_types=record_types,
                offset=0, window=window, deadline=deadline, by_key=True, listed=True,
            ))
            by_entity = await _within(deadline, _admit_windows(graph_provider, context, candidates, limit_per_entity=1))
        except TimeoutError:
            return ReadableProbe(found=found, complete=False)
        for key in list(rest):
            rows = _rows_for(by_entity, *key)
            if rows:
                found[key] = 0
                del rest[key]
            elif rows.window_size < window:
                del rest[key]
            else:
                # Every candidate of the window was decided and none passed: the next window starts after the last.
                window_rows = candidates.get(key)
                last = str(window_rows[-1].get("_key") or "") if window_rows else ""
                if not last:
                    # Fail closed: without the cursor the next window could only repeat or skip candidates.
                    raise EntityAccessError("Entity record walk got a full window without a cursor")
                rest[key] = {**rest[key], "after": last}
        round_index += 1
    return ReadableProbe(found=found, complete=True)


async def readable_person_offsets(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    people: list[list[tuple[str, str]]],
    *,
    edge_types: Iterable[str],
    record_types: list[str] | None = None,
) -> list[int | None]:
    """For each person (the ``(collection, id)`` nodes of one email), the candidate offset of
    their newest record linked by ``edge_types`` that the user can read, or
    None: none readable, or the probe ran out of time first (see
    :func:`first_readable_offsets`). A person decided None must not be
    shown, counted or hinted at."""
    edges = list(edge_types)
    refs = [_person_ref(ids, edges) for ids in people]
    found = await first_readable_offsets(graph_provider, context, refs, record_types=record_types)
    return [found.get((PERSON_ENTITY_TYPE, ref["id"])) for ref in refs]


async def _list_ref_records(
    graph_provider: "IGraphDBProvider",
    context: EntityAccessContext,
    ref: dict[str, Any],
    *,
    record_types: list[str] | None,
    limit: int,
    offset: int,
    max_scan: int = MAX_SCAN_PER_CALL,
    deadline_seconds: float | None = None,
) -> EntityRecordPage:
    entity_id, entity_type = ref["id"], ref["type"]
    limit = max(1, limit)
    connector_ids = context.connector_scope(entity_type, entity_id)
    if not connector_ids:
        return EntityRecordPage(records=[], next_offset=None)

    records: list[dict[str, Any]] = []
    scanned = 0
    capped = False
    budget = LISTING_DEADLINE_SECONDS if deadline_seconds is None else deadline_seconds
    deadline = time.monotonic() + max(0.0, budget)
    planned_window = min(max(limit * 4, LISTING_WINDOW_MIN), LISTING_WINDOW_MAX)
    while scanned < max_scan:
        if scanned and time.monotonic() >= deadline:
            logger.info(
                "entity listing stopped at its deadline org=%s entity=%s/%s offset=%d found=%d",
                context.org_id, entity_type, entity_id, offset, len(records),
            )
            return EntityRecordPage(records=records, next_offset=offset, capped=capped)
        window = min(planned_window, max_scan - scanned)
        # Sparse access widens the next window, so finding a few readable
        # records among many takes a few queries, not dozens.
        planned_window = min(planned_window * 2, LISTING_WINDOW_MAX)
        fetch = _fetch_permitted(
            graph_provider,
            context,
            [{**ref, "connectorIds": connector_ids}],
            record_types=record_types,
            limit_per_entity=limit - len(records),
            offset=offset,
            window=window,
            deadline=deadline,
        )
        if not scanned:
            # Bounded here too: the server limit alone leaves a stalled
            # connection free to hold the call. Nothing is found yet, so a
            # timeout is an access failure, not an empty page.
            try:
                by_entity = await _within(deadline + SERVER_TIMEOUT_GRACE_SECONDS, fetch)
            except TimeoutError as exc:
                raise EntityAccessError("Entity record lookup timed out") from exc
        else:
            # A later window cut by the deadline ends the page where it is,
            # instead of failing the call and losing what was found.
            try:
                by_entity = await _within(deadline, fetch)
            except TimeoutError:
                logger.info(
                    "entity listing window cut at its deadline org=%s entity=%s/%s offset=%d found=%d",
                    context.org_id, entity_type, entity_id, offset, len(records),
                )
                return EntityRecordPage(records=records, next_offset=offset, capped=capped)
        rows = _rows_for(by_entity, entity_type, entity_id)
        capped = capped or rows.capped
        records.extend(rows)
        offset += rows.examined
        scanned += rows.examined
        if len(records) >= limit:
            more = rows.examined < rows.window_size or rows.window_size == window
            return EntityRecordPage(
                records=records[:limit],
                next_offset=offset if more else None,
                capped=capped,
            )
        if rows.window_size < window:
            if capped:
                logger.info(
                    "entity listing reached the scan cap org=%s entity=%s/%s offset=%d",
                    context.org_id, entity_type, entity_id, offset,
                )
            return EntityRecordPage(records=records, next_offset=None, capped=capped)
    return EntityRecordPage(records=records, next_offset=offset, capped=capped)


__all__ = [
    "AdmittedIds",
    "admit",
    "COUNT_MAX_RECORDS",
    "RecordCount",
    "count_accessible_entity_records",
    "EntityAccessContext",
    "EntityAccessError",
    "EntityHit",
    "EntityRecordPage",
    "EntitySearchHits",
    "PREVIEW_RECORD_COUNT",
    "RECORD_ENTITY_TYPE",
    "NAMED_ENTITY_TYPE",
    "ORGANIZATION_ENTITY_TYPE",
    "PERSON_ENTITY_TYPE",
    "RECORD_GROUP_ENTITY_TYPE",
    "SEARCHABLE_ENTITY_TYPES",
    "SEARCH_SCOPE_MAX_ENTITIES",
    "SEARCH_SCOPE_MAX_RECORDS",
    "SEARCH_SCOPE_MAX_SCAN",
    "TAXONOMY_ENTITY_TYPES",
    "admitted_node_ids",
    "first_readable_offsets",
    "probe_any_readable",
    "probe_first_readable",
    "ReadableProbe",
    "get_entity_access_context",
    "list_accessible_entity_records",
    "list_accessible_person_records",
    "readable_person_offsets",
    "search_entities_for_user",
    "with_more_records",
]
