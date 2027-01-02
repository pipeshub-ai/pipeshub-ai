"""
Comprehensive Graph Database Provider Interface

This interface defines all database operations needed by the application,
abstracting away the specific database implementation (ArangoDB, Neo4j, etc.).

All methods support optional transaction parameter for atomic operations.
"""

import asyncio
import contextlib
import logging
import re
import time
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Optional, Protocol, TypeVar

from app import edition as _edition
from app.config.constants.arangodb import (
    WAITING_RECORD_STATUSES,  # noqa: F401 - the stores import it from here
    CollectionNames,
    Connectors,
    DeleteSource,
    OriginTypes,
    ProgressStatus,
    RecordRelations,
    RecordTypes,
)
from app.connectors.sources.localKB.handlers.kh_merge import key_for
from app.core.org_context import instrument_org_methods
from app.exceptions.graph_db_exceptions import (
    KnowledgeHubListingBusy,
    PermissionVerificationUnavailableError,
    listing_busy,
)
from app.models.entities import Person
from app.modules.authz.shared_chat_files import without_closed_chat_files
from app.services.graph_db import attr_rev
from app.services.graph_db.capture.runtime import install_capture
from app.services.graph_db.common.app_opens import app_opens
from app.services.graph_db.common.link_marks import OwedLinkHolder, OwedLinkKey
from app.services.graph_db.common.record_group_stamp import (
    stamp_generic_record_group_writes,
)
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    is_live_record,
    is_searchable_record,
)
from app.services.graph_db.conditions import Cond, EdgeSpec
from app.services.graph_db.copy_fence import CopyFence
from app.services.graph_db.push_claim import PushClaim, PushExpect, PushSet
from app.services.graph_db.record_choice import keep_smallest
from app.services.graph_db.taxonomy import MAX_TAXONOMY_ALIASES
from app.utils import error_class
from app.utils.concurrency import GRAPH_FANOUT_CONCURRENCY, gather_with_concurrency
from app.utils.error_class import error_text
from app.utils.kh_breadcrumbs import browse_scope
from app.utils.kh_chain_tops import place_chain_tops
from app.utils.request_deadline import request_deadline
from app.utils.time_conversion import get_epoch_timestamp_in_ms

_T = TypeVar("_T")

# Set by `KnowledgeHubService._walk_pages` while it reads the rows before a numbered page, for that one request: those reads only place the
# page, so a backend may decide its listing once for all of them and leave out what only a row on show needs. The page itself is read without it.
# ``page_rows`` is the page's own size, for a backend that must read no more than a page at a time.
KH_SKIP_READS: ContextVar[dict[str, Any] | None] = ContextVar("kh_skip_reads", default=None)

# Set once `stamp_kh_listing_state` has covered every node written before.
KH_LISTING_STATE_FLAG = "/migrations/kh_listing_state_v1"
# Set once `stamp_kh_children_order` has covered every hierarchy edge written before.
KH_CHILDREN_ORDER_FLAG = "/migrations/kh_children_order_v1"

# The record fields a page of `list_unsupported_page` carries besides `_key`.
UNSUPPORTED_PAGE_FIELDS = (
    "orgId", "connectorId", "recordType", "recordName", "mimeType", "sizeInBytes", "isInternal", "isPlaceholder",
    "reason",
)

# The two sets of INDEXED records whose enrichment may wait for a stage hand-off that was lost: what ``get_extraction_waiting_page`` pages.
EXTRACTION_WAITING_KINDS = ("queued", "deferred")


class WaitingRecordPage(list):
    """A page of ``get_waiting_record_page``: the org's records (a list of documents) and what the read saw besides them.

    ``rows_read`` is how many rows of the connector the seek returned (the page is the last when it is below the limit), ``last_key`` the key of the last of
    them (where the walk continues: a row of another org is read, counted, and not returned), and ``foreign_org_rows`` how many of the rows read belong to
    another org than the connector's walk (a record whose ``orgId`` is not that of its connector's owner: a data inconsistency the sweep reports and does not
    send). A store whose read cannot see another org's rows reports 0."""

    def __init__(self, rows: Any = (), *, rows_read: int | None = None, last_key: str | None = None, foreign_org_rows: int = 0, last_clock: float | None = None, unmarked: list[str] | None = None) -> None:  # noqa: ANN401
        super().__init__(rows)
        self.rows_read = len(self) if rows_read is None else rows_read
        self.last_key = last_key if last_key is not None else (self[-1].get("_key") if self else None)
        self.foreign_org_rows = foreign_org_rows
        # The clock of the last row, for the seeks that order by one (the queue time, the end of a wait): with ``last_key`` it is where the walk continues.
        self.last_clock = last_clock
        # Keys of the rows of the page that wait but lack the marker the due seek reads (Neo4j: the label, ArangoDB: waitingMarker), which only the store can say;
        # None where the store keeps no marker (PostgreSQL), so nothing is unmarked there.
        self.unmarked = unmarked


# The three kinds of waiting record the stranded-record sweep seeks apart (``get_waiting_split_page``).
WAITING_SPLIT_KINDS = ("due", "deferral", "upload")

# Hierarchy hops the access check walks. Whatever lists what the check may admit
# has to follow inheritance at least this far, or deeper records drop out unseen.
ACCESS_WALK_MAX_DEPTH = 50

# Neo4j's connector gate finds a grantee's Apps from the grantee while it holds at most this many PERMISSION edges, and from the org's
# Apps beyond: those edges are mostly grants on records, so a grantee with many reads them all to find a few Apps.
GATE_GRANTEE_SCAN_MAX = 5000

# Seconds each statement of an access check behind a read may run (`check_access(timeout=)`):
# someone is waiting for the page, and a check that runs out fails as unavailable, so the page
# hides what it could not confirm. A check of 500 ids takes tens of milliseconds to a few hundred.
ACCESS_CHECK_READ_TIMEOUT_SECONDS = 2.0

FOLDER_CHANGED_DURING_DELETE_MESSAGE = (
    "Records were moved into this folder while it was being deleted, so nothing was deleted. "
    "Try the delete again."
)


class FolderChangedDuringDelete(RuntimeError):
    """Records were moved into a folder while it was being deleted; nothing was deleted."""


class MoveDestinationMissing(RuntimeError):
    """The parent a record was being moved under is not in the graph, or is in the trash; nothing was written."""

    def __init__(self, record_id: str, parent_record_id: str) -> None:
        super().__init__(
            f"Record {record_id} was not moved: its new parent {parent_record_id} "
            "is not in the graph or is in the trash"
        )


@dataclass
class ScopeCursor:
    """Where ``backfill_code_path_scope`` resumes its walk of the code files, by key: ``after`` is the last key (``org``'s, on a store that
    walks org by org) a batch examined, ``exhausted`` is set when none is left. A batch with a cursor reads only keys past it, so the whole walk
    reads each code file once instead of re-reading the filled ones in front of the pending ones."""
    org: str | None = None
    after: str | None = None
    exhausted: bool = False


@dataclass(frozen=True)
class RefAccess:
    """What ``IGraphDBProvider.get_ref_access`` found for a set of storage document ids.

    ``linked``: ids named by any record or file link (so the id is somebody's content, whoever uploaded it).
    ``readable``: ids with a granting record the caller can read. Record ids are never exposed.
    """

    linked: frozenset[str] = frozenset()
    readable: frozenset[str] = frozenset()


#: Linking records taken per document and per call; any readable one grants, more than the cap is not an error.
REF_LINKS_PER_DOC = 8

# Fields that name a node, which are stored differently on each store (Arango's ``_key``, a node's ``id``).
_NODE_KEY_FIELDS = frozenset({"_key", "_id", "id"})


def refuse_key_field(field_name: str) -> None:
    """Refuse a key field in ``remove_nodes_by_field``: it matches on one store and silently on none of the others."""
    if field_name in _NODE_KEY_FIELDS:
        raise ValueError(f"remove_nodes_by_field cannot match on the key field {field_name!r}; use delete_nodes")
REF_LINKS_PER_CALL = 128
#: The fields every store returns with a record whatever is asked: its key in each store's spelling.
RECORD_KEY_FIELDS = frozenset({"_key", "_id", "id"})
_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def record_projection(fields: Iterable[str] | None) -> tuple[str, ...] | None:
    """The record fields a projected ``get_records_by_record_ids`` reads, sorted, without the key fields (always returned);
    None for every field. A name that is not a plain identifier is refused: it reaches the query text."""
    if fields is None:
        return None
    out = tuple(sorted(set(fields) - RECORD_KEY_FIELDS))
    bad = [f for f in out if not _FIELD_NAME.fullmatch(f)]
    if bad:
        raise ValueError(f"not a record field name: {bad[0][:40]!r}")
    return out


@dataclass(frozen=True)
class AccessCheck:
    """What ``IGraphDBProvider.check_access`` found accessible."""

    #: The asked node ids the user may access.
    node_ids: frozenset[str] = frozenset()
    #: Each accessible virtual record id, with the record to cite for it.
    records_by_vrid: dict[str, str] = field(default_factory=dict)
    #: The accessible asked nodes that every given scope admits (all of
    #: ``node_ids`` when no scope was given).
    node_ids_in_scope: frozenset[str] = frozenset()
    #: Asked nodes that are placeholder stubs. They are in ``node_ids`` so a
    #: browse can open them, and never in ``records_by_vrid``.
    placeholder_ids: frozenset[str] = frozenset()
    #: Each accessible asked node's current name, read by the same query.
    names: dict[str, str] = field(default_factory=dict)
    #: Asked records and virtual record ids left out of all the above because the check could not decide them (a file
    #: in too many chats). A list goes on without them.
    undecided: frozenset[str] = frozenset()

    def opens(self, node_id: str) -> bool:
        """Whether the user may access this one node, for a caller about to open it: an undecided one raises
        ``PermissionVerificationUnavailableError`` instead of reading as "no"."""
        if node_id in self.undecided:
            raise PermissionVerificationUnavailableError()
        return node_id in self.node_ids


@dataclass(frozen=True)
class AccessibleContainers:
    """The containers a user may search, in place of enumerating their records.

    Consumed as a vector-DB predicate::

        orgId == org_id
        AND (connectorIds IN app_ids
             OR recordGroupIds IN (trusted | verify)
             OR rootRecordGroupIds IN root_group_ids
             OR virtualRecordId IN direct_records)

    Every field *widens* — the filter admits records the user cannot read, and
    the search verifier (``check_access``) is what makes the answer exact.
    That asymmetry is the whole design: a container the user cannot reach costs
    precision, a container wrongly omitted costs recall with no error to notice.
    So bounds below fail over to ``fallback_reason`` rather than truncating.

    ``trusted`` vs ``verify`` is the only performance lever. A group lands in
    ``trusted`` solely when it declares ``PermissionModel.RECORD_GROUP_LEVEL``; unset —
    which is every group until a connector says otherwise — means ``verify``.

    Collections/KBs arrive in ``app_ids``, never in the group sets: a KB record
    carries ``connectorIds = [kbId]`` and an empty ``recordGroupIds`` by design
    (see ``services.vector_db.membership._record_group_id_from_edge``). Routing
    them into the group sets makes every uploaded document invisible.

    Note the empty convention inverts ``get_accessible_connector_types``, where
    empty means "could not narrow". Here empty with ``fallback_reason is None``
    means the user genuinely reaches nothing; "could not narrow" is
    ``fallback_reason``.

    ``scope_connector_ids`` echoes the request's ``apps`` ∪ ``kb`` scope the
    sets were narrowed to (None when unscoped). Scope only ever removes
    containers; the caller compares the echo against its own reading of the
    request, so a provider that ignored the scope cannot silently widen it.
    """

    app_ids: frozenset[str] = frozenset()
    #: The subset of ``app_ids`` whose connector declares ``APP_LEVEL``
    app_ids_trusted: frozenset[str] = frozenset()
    record_group_ids_trusted: frozenset[str] = frozenset()
    record_group_ids_verify: frozenset[str] = frozenset()
    direct_records: Mapping[str, str] = field(default_factory=dict)
    #: Groups matched against a record's root instead of its own group, for
    #: connectors where every descendant inherits (Slack: channels, so a
    #: workspace costs one id per channel rather than one per thread).
    root_group_ids: frozenset[str] = frozenset()
    fallback_reason: str | None = None
    scope_connector_ids: frozenset[str] | None = None

    @property
    def record_group_ids(self) -> frozenset[str]:
        """Both group sets, as the vector filter sees them — it cannot tell them
        apart, and separating them there would only cost a clause."""
        return self.record_group_ids_trusted | self.record_group_ids_verify

    @property
    def is_empty(self) -> bool:
        return not (
            self.app_ids
            or self.record_group_ids_trusted
            or self.record_group_ids_verify
            or self.root_group_ids
            or self.direct_records
        )

    @property
    def usable(self) -> bool:
        """Whether a container filter may be built from this at all."""
        return self.fallback_reason is None and not self.is_empty


#: Filter keys that name containers (connector and Collection app ids) rather
#: than record-level predicates. Treated as one scope: ``apps`` ∪ ``kb``.
CONTAINER_SCOPE_FILTER_KEYS = ("apps", "kb")

#: A control flag rather than a filter: a project-scoped chat sets it so an
#: empty ``apps``/``kb`` selection means "search nothing" instead of falling
#: back to everything the user can reach. Carried inside ``filters`` by
#: `ChatQuery.strictScope` (see `api/routes/chatbot.py`).
STRICT_SCOPE_FILTER_KEY = "strictScope"

#: Record-level filters no container can express: who holds a role on a record
#: (``people``). Present, even empty, it keeps the record-id path: a container
#: would widen it to everything.
PEOPLE_FILTER_KEY = "people"
RECORD_PREDICATE_FILTER_KEYS = (PEOPLE_FILTER_KEY,)

#: Filter keys that select below app level: a record group with its nested
#: groups, a folder or record with everything under it, and one record alone.
SELECTION_FILTER_KEYS = ("recordGroups", "records", "recordsExact")

#: Set by the server, never taken from a client: the apps a selection touches,
#: and the bounds a cited record must lie in, each in the shape of a selection:
#: a saved agent's sources, a project's, and what the user let a connected app
#: (an OAuth app or a personal access token) see.
SELECTION_APPS_FILTER_KEY = "selectionApps"
AGENT_BOUND_FILTER_KEYS = {
    "allowedApps": "apps",
    "allowedRecordGroups": "recordGroups",
    "allowedRecords": "records",
}
PROJECT_BOUND_FILTER_KEYS = {
    "projectApps": "apps",
    "projectRecordGroups": "recordGroups",
    "projectRecords": "records",
}
CONNECTION_APPS_FILTER_KEY = "connectionApps"
CONNECTION_BOUND_FILTER_KEYS = {
    CONNECTION_APPS_FILTER_KEY: "apps",
    "connectionRecordGroups": "recordGroups",
    "connectionRecords": "records",
}
#: One more family a build may add (``app.edition``), in the same shape; empty here.
EXTRA_BOUND_FILTER_KEYS: dict[str, str] = dict(_edition.EXTRA_BOUND_FILTER_KEYS)
ALLOWED_FILTER_KEYS = {
    **AGENT_BOUND_FILTER_KEYS, **PROJECT_BOUND_FILTER_KEYS, **CONNECTION_BOUND_FILTER_KEYS,
    **EXTRA_BOUND_FILTER_KEYS,
}
#: Every server-set key that limits a turn's rows and must survive each hop from the turn to ``check_access``: the bounds above and the keys a
#: build adds (``app.edition.EXTRA_REQUEST_FILTER_KEYS``). A hop that copies only ``ALLOWED_FILTER_KEYS`` loses an added filter silently.
SCOPE_CARRIED_FILTER_KEYS = (*ALLOWED_FILTER_KEYS, *_edition.EXTRA_REQUEST_FILTER_KEYS)


class RowScope(Protocol):
    """Decides whether a ``check_access`` row lies inside a selection.

    A scope may also set ``needs_ancestors = True``. Its rows then carry ``ancestorIds``, the ids above the row
    (``edition_services.row_ancestors``, asked once for the batch); none when this build looks them up for nobody.
    A scope that does not set it sees the row as the store returned it."""

    def admits(self, row: Mapping[str, Any]) -> bool: ...


async def with_ancestors(
    graph_provider: "IGraphDBProvider", org_id: str, rows: list[dict[str, Any]], scopes: Iterable[RowScope],
) -> list[dict[str, Any]]:
    """``rows`` with ``ancestorIds`` added, in one lookup for the batch, when any of ``scopes`` needs them; ``rows``
    as they are otherwise (and then nothing is looked up)."""
    if not rows or not any(getattr(scope, "needs_ancestors", False) for scope in scopes):
        return rows
    from app import edition_services

    found = await edition_services.row_ancestors(graph_provider, org_id, rows)
    return [{**row, "ancestorIds": list(found.get(row.get("id"), ()))} for row in rows]

#: Set on a record by ``update_queued_duplicates_status`` in the same write
#: that promotes its queued duplicates, and cleared by the indexing handler once
#: their taxonomy has been copied. Declared in the strict records schema.
DUPLICATE_RECONCILE_PENDING_FIELD = "duplicateReconcilePending"
# When the retry sweep may next pick a pending primary up (epoch ms), and how
# many retries failed; both re-armed by every promotion. The due time also
# fences the flag clear: a sweep clears only the promotion it read.
DUPLICATE_RECONCILE_DUE_AT_FIELD = "duplicateReconcileDueAt"
DUPLICATE_RECONCILE_ATTEMPTS_FIELD = "duplicateReconcileAttempts"
# Monotonic: every arm increments it in the same write, and every clear is fenced on the value it read
# before reconciling. The due time alone cannot tell two arms of the same millisecond apart.
DUPLICATE_RECONCILE_TOKEN_FIELD = "duplicateReconcileToken"
# The record handler reconciles within seconds of a promotion; only after this
# is the primary the retry sweep's to take.
DUPLICATE_RECONCILE_GRACE_MS = 10 * 60 * 1000
# The connector (app) node property that holds the connector's declaration (``get_connector_declarations``).
CONNECTOR_DECLARATION_FIELD = "connectorDeclaration"


CLASSIFY_OWED_FIELD = "classifyOwed"
CLASSIFY_OWED_DUE_AT_FIELD = "classifyOwedDueAt"
ENTITIES_OWED_FIELD = "entitiesOwed"
ENTITIES_OWED_DUE_AT_FIELD = "entitiesOwedDueAt"
#: Stage name -> (marker field, due-time field) of the enrichment a duplicate copy still owes.
OWED_FIELDS: Mapping[str, tuple[str, str]] = MappingProxyType({
    "classify": (CLASSIFY_OWED_FIELD, CLASSIFY_OWED_DUE_AT_FIELD),
    "entities": (ENTITIES_OWED_FIELD, ENTITIES_OWED_DUE_AT_FIELD),
})
#: When a copy began to owe (epoch ms): the wait before a copy that cannot be settled is read again grows with it, and a copy that has
#: owed too long is given up (``followers.OWED_GIVE_UP_MS``).
OWED_SINCE_FIELD = "owedSince"
def other_owed_marker(stage: str) -> str:
    """The marker of the other follower stage: a settle that removes ``stage``'s marker drops ``owedSince`` only when this one is absent too."""
    return next(marker for name, (marker, _due) in OWED_FIELDS.items() if name != stage)


#: Every owed-enrichment marker and due time: what a record drops when it leaves its revision or vrid.
OWED_MARKER_FIELDS = frozenset({*(name for pair in OWED_FIELDS.values() for name in pair), OWED_SINCE_FIELD})
#: Fields that describe one content revision: every write that moves a record to another
#: ``contentRev`` (or vrid) drops them in the same statement. Markers are present-or-absent, never false.
REVISION_BOUND_FIELDS = frozenset({
    "pageCount",
    CLASSIFY_OWED_FIELD,
    CLASSIFY_OWED_DUE_AT_FIELD,
    ENTITIES_OWED_FIELD,
    ENTITIES_OWED_DUE_AT_FIELD,
    OWED_SINCE_FIELD,
})


def next_reconcile_token(record: Mapping[str, Any]) -> int:
    """The arm token after ``record``'s: every arm increments it, every clear compares it (so two arms
    in the same millisecond are told apart)."""
    token = record.get(DUPLICATE_RECONCILE_TOKEN_FIELD)
    return (token if isinstance(token, int) and not isinstance(token, bool) else 0) + 1


def copy_enrichment_fields(
    new_indexing_status: str,
    primary: Mapping[str, Any],
    now_ms: int,
    *,
    entities_owed: bool = False,
    owed_markers: bool = True,
) -> dict[str, Any]:
    """The enrichment fields of a duplicate copy written COMPLETED, EMPTY or failed alongside ``primary``.

    A copy is searchable once its twin is indexed, so it never waits for the twin's classification.
    Its ``extractionStatus`` is never QUEUED, IN_PROGRESS or PAUSED (nothing would finalise it);
    when it still owes enrichment it is NOT_STARTED and carries the owed markers, written in the same
    statement as its indexing status. The follower settle later writes the outcome and removes the markers.

    * COMPLETED: NOT_STARTED, the twin's ``contentRev``, ``classifyOwed`` (unless the twin's classification is deferred to first
      use) and ``entitiesOwed`` when named-entity extraction is enabled, each with its due time
      now + ``DUPLICATE_RECONCILE_GRACE_MS``. A twin with no extraction status predates the status
      write; its copy takes COMPLETED as the old mapping did and owes nothing.
    * EMPTY: EMPTY. PASSWORD_PROTECTED: SKIPPED. Anything else: FAILED.

    ``lastExtractionTimestamp`` is not stamped; the settle stamps it with the outcome.
    """
    if new_indexing_status == ProgressStatus.EMPTY.value:
        return {"extractionStatus": ProgressStatus.EMPTY.value}
    if new_indexing_status == ProgressStatus.PASSWORD_PROTECTED.value:
        return {"extractionStatus": ProgressStatus.SKIPPED.value}
    if new_indexing_status != ProgressStatus.COMPLETED.value:
        return {"extractionStatus": ProgressStatus.FAILED.value}
    if not primary.get("extractionStatus") or not owed_markers:
        # A store whose record schema does not declare the owed markers yet (see ``accepts_owed_copy_fields``) is written as before they
        # existed: the copy takes COMPLETED and owes nothing.
        return {"extractionStatus": ProgressStatus.COMPLETED.value}
    fields: dict[str, Any] = {"extractionStatus": ProgressStatus.NOT_STARTED.value}
    if primary.get("contentRev"):
        # The copy follows the revision of the twin whose vrid it now holds: the followers find it, and the settle
        # fences on it, by ``(vrid, contentRev)``. A copy that waited QUEUED may have no revision of its own yet.
        fields["contentRev"] = primary["contentRev"]
    due = now_ms + DUPLICATE_RECONCILE_GRACE_MS
    deferred = (
        primary.get("extractionStatus") == ProgressStatus.NOT_STARTED.value
        and bool(primary.get("extractionDeferred"))
    )
    if not deferred:
        fields[CLASSIFY_OWED_FIELD] = True
        fields[CLASSIFY_OWED_DUE_AT_FIELD] = due
    if entities_owed:
        fields[ENTITIES_OWED_FIELD] = True
        fields[ENTITIES_OWED_DUE_AT_FIELD] = due
    if CLASSIFY_OWED_FIELD in fields or ENTITIES_OWED_FIELD in fields:
        fields[OWED_SINCE_FIELD] = now_ms
    return fields


def record_filter_scope(filters: "Mapping[str, Any] | None", connector_ids: "Iterable[str]") -> dict[str, Any]:
    """``filters`` with its scope keys replaced by ``connector_ids``: what ``record_filter_readable`` reads the
    enumeration with. The engine's connectors are already the ones the enumeration would read for the search (the
    scope, the gated apps, the demo exclusion, a Collection named or not hidden), so naming them as the scope keeps
    the enumeration's own rules and only narrows its walks to those connectors."""
    out = {k: v for k, v in (filters or {}).items() if k not in CONTAINER_SCOPE_FILTER_KEYS}
    out["apps"] = sorted({str(c) for c in connector_ids if c})
    return out


def gate_opens_every_record(gated_apps: "Iterable[Mapping[str, Any]]", connector_ids: "Iterable[str]",
                            exclude_app_ids: "Iterable[str]" = ()) -> list[str]:
    """Of the apps a user passes the gate of (``get_gated_apps``' docs), the ones among ``connector_ids`` that open
    every record of theirs to whoever passes it (``app_opens``): a Collection or an app-level connector, not one limited to its
    creator. ``check_access`` may admit any record of those, whichever grant passed the gate, so
    ``record_filter_readable`` reads them whole unless its enumeration's connector read listed them whole (``listed_whole``)."""
    wanted = {str(c) for c in connector_ids if c} - {str(a) for a in exclude_app_ids}
    out: set[str] = set()
    for app in gated_apps or ():
        app_id = str(app.get("_key") or app.get("id") or "")
        if app_id in wanted and app_opens(app):
            out.add(app_id)
    return sorted(out)


def requested_scope_ids(filters: "Mapping[str, Any] | None") -> tuple[str, ...] | None:
    """The app ids a request is scoped to, or None when it is unscoped.

    ``apps`` and ``kb`` are one scope: a Collection id is honoured under either
    key, as is a connector id. Ordered (``apps`` first) and de-duplicated,
    because the record-id path resolves a shared virtualRecordId to whichever
    scoped app it queries first.

    Unscoped only when both keys are absent, None or an empty list. Anything
    else is scoped, and values that cannot be an app id contribute nothing — so
    ``[""]``, ``[None]`` or a bare string narrow to nothing rather than widening
    to everything. ``NO_KB_SELECTED`` is kept as-is: it matches no app, which is
    exactly what an agent sending it alone means.
    """
    filters = filters or {}
    raw_values = [filters.get(key) for key in CONTAINER_SCOPE_FILTER_KEYS]
    # `strictScope` is deliberately not part of the scope: it says how an
    # EMPTY scope must be read, not which containers were asked for.
    if all(value is None or (isinstance(value, (list, tuple)) and not value) for value in raw_values):
        return None

    ordered: dict[str, None] = {}
    for value in raw_values:
        if not isinstance(value, (list, tuple)):
            continue
        for item in value:
            if isinstance(item, str) and item:
                ordered.setdefault(item, None)
    return tuple(ordered)


def _unsupported_container_filters(
    filters: "dict[str, list[str]] | None",
    time_range: "dict[str, int] | None",
) -> str | None:
    """Why this request cannot be expressed as containers, or None if it can.

    ``apps`` and ``kb`` are supported: they name containers, and both the
    container query and the verifier intersect against them. ``strictScope``
    is a control flag the container query honours too (an empty scope under it
    reaches nothing rather than everything). The rest — departments,
    categories, languages, topics — and any time range are record-level
    predicates with no container equivalent at all, and so is ``people``
    (``RECORD_PREDICATE_FILTER_KEYS``), even as an empty list.
    """
    if time_range:
        return "unsupported_filter:time_range"
    present = sorted(
        key
        for key, values in (filters or {}).items()
        if (values or (key in RECORD_PREDICATE_FILTER_KEYS and values is not None))
        and key not in CONTAINER_SCOPE_FILTER_KEYS
        and key != STRICT_SCOPE_FILTER_KEY
    )
    if present:
        return f"unsupported_filters:{','.join(present)}"
    return None


def _containers_from_row(
    row: "dict | None",
    *,
    logger: Any,  # noqa: ANN401
    scope_connector_ids: frozenset[str] | None,
) -> AccessibleContainers:
    """Turn one provider result row into ``AccessibleContainers``.

    Shared because the bounds are correctness, not tuning: a backend that
    truncated where the other fell back would answer the same permission
    question differently. Every bound here fails over rather than trimming.
    """
    from app.services.graph_db.common.utils import (
        CONTAINER_FILTER_MAX_TERMS,
        MAX_DIRECT_GRANT_RECORDS,
    )

    if not isinstance(row, dict):
        # No row means the user document did not resolve. Distinct from "reaches
        # nothing", which is a row with empty sets.
        return AccessibleContainers(fallback_reason="user_not_found")

    unsafe = [str(a) for a in (row.get("unsafeApps") or []) if a]
    if unsafe:
        # Points for a connector whose membership arrays were never written (or
        # whose backfill gave up) carry empty connectorIds/recordGroupIds, so a
        # container filter cannot see them at all. All-or-nothing per request:
        # a mixed filter would be dominated by the unsafe half on day one.
        return AccessibleContainers(
            fallback_reason=f"membership_not_backfilled:{unsafe[0]}"
        )

    direct_rows = [r for r in (row.get("direct") or []) if isinstance(r, dict)]
    if len(direct_rows) > MAX_DIRECT_GRANT_RECORDS:
        logger.warning(
            "get_accessible_containers: %d direct-grant records exceeds %d; "
            "falling back to record ids. A connector is granting per record "
            "without creating record groups.",
            len(direct_rows),
            MAX_DIRECT_GRANT_RECORDS,
        )
        return AccessibleContainers(
            fallback_reason=f"direct_grant_overflow:{len(direct_rows)}"
        )

    app_ids = frozenset(str(a) for a in (row.get("appIds") or []) if a)
    # Intersected with app_ids rather than taken at face value: a backend that
    # forgets the new key yields an empty set and simply verifies everything,
    # which is the safe direction.
    app_ids_trusted = frozenset(
        str(a) for a in (row.get("trustedApps") or []) if a
    ) & app_ids
    trusted = frozenset(str(g) for g in (row.get("trusted") or []) if g)
    verify = frozenset(str(g) for g in (row.get("verify") or []) if g)
    root_groups = frozenset(str(g) for g in (row.get("rootGroups") or []) if g)
    direct = {
        str(r["vid"]): str(r["rid"])
        for r in direct_rows
        if r.get("vid") and r.get("rid")
    }

    total = len(app_ids) + len(trusted) + len(verify) + len(root_groups) + len(direct)
    if total > CONTAINER_FILTER_MAX_TERMS:
        logger.warning(
            "get_accessible_containers: %d filter terms exceeds %d; "
            "falling back to record ids.",
            total,
            CONTAINER_FILTER_MAX_TERMS,
        )
        return AccessibleContainers(fallback_reason=f"too_many_terms:{total}")

    return AccessibleContainers(
        app_ids=app_ids,
        app_ids_trusted=app_ids_trusted,
        record_group_ids_trusted=trusted,
        record_group_ids_verify=verify,
        root_group_ids=root_groups,
        direct_records=direct,
        scope_connector_ids=scope_connector_ids,
    )

if TYPE_CHECKING:
    from fastapi import Request

    from app.models.entities import (
        AppRole,
        AppUser,
        AppUserGroup,
        FileRecord,
        Record,
        RecordGroup,
        User,
    )
    from app.modules.named_entities.graph_ops import NamedEntityQuery
    from app.modules.retrieval.entity_permissions import AdmittedIds
    from app.modules.retrieval.record_query.folded import RowFields
    from app.modules.retrieval.record_query.pushdown import Pushdown
    from app.services.graph_db.common.full_sync_unlink import FullSyncRemovalPlan
    from app.services.graph_db.common.record_filter_spec import RecordFilterSpec
    from app.services.graph_db.common.record_query_rows import (
        CandidateKey,
        RecordCandidates,
    )
    from app.services.graph_db.common.utils import (
        EntityCandidateRows,
        PermittedEntityRows,
    )
    from app.services.permissions.ports import HierarchyView, StampGraph


def _distinct_connector_types(apps: "list[dict] | None") -> list[str]:
    """Distinct ``type`` values from a list of app documents, order preserved.

    Shared by every provider: the app documents have the same shape whichever
    graph returned them, so the extraction belongs beside the contract rather
    than duplicated per backend. Apps without a type are skipped — an
    untyped app cannot narrow anything, and guessing one would narrow the
    search to a collection that does not exist.
    """
    types: list[str] = []
    seen: set[str] = set()
    for app in apps or []:
        if not isinstance(app, dict):
            continue
        app_type = app.get("type")
        if not app_type:
            continue
        value = str(app_type)
        if value not in seen:
            seen.add(value)
            types.append(value)
    return types


# Bounds get_records_by_external_ids: an item indexed by more connector instances than this is rare.
MAX_INDEXED_COPIES_PER_ITEM = 8


@dataclass(frozen=True)
class CodeFileInfo:
    """Code file metadata returned by get_code_file_info_for_records.

    file_path: repo-relative path (from codeFiles.filePath or records.recordName)
    referenced_names: symbol names the file references (calls, imports, type refs)
    changed_names: names whose definitions the file added, removed or changed
        in recent projections, so a build re-resolves the files referencing them
    has_code_file: False for a source file with no codeFiles node (a .py
        uploaded to a KB), which records neither list
    commit_sha: the commit the file was synced at (codeFiles.commitSha, written
        by the git connectors); None for a file with no commit
    """
    file_path: str
    referenced_names: tuple[str, ...] = ()
    changed_names: tuple[str, ...] = ()
    has_code_file: bool = True
    commit_sha: str | None = None


class IGraphDBProvider(ABC):
    """
    Comprehensive interface for graph database operations.

    This interface abstracts all database operations used throughout the application,
    allowing for multiple database implementations (ArangoDB, Neo4j, etc.) to be
    swapped via configuration.

    Design Principles:
    - All methods are database-agnostic (generic terms like 'document', 'collection', 'edge')
    - Transaction support is optional but consistent across all operations
    - Methods return Python native types (Dict, List) not database-specific objects
    - Error handling returns None/False rather than raising exceptions (where appropriate)

    Data Format Specifications:

    1. Node/Document Format:
       Nodes use a generic 'id' field for identification (not database-specific like '_key').
       Example:
       {
           "id": "user123",              # Generic node identifier
           "orgId": "org456",
           "email": "user@example.com",
           # ... other node properties
       }

       Implementation Note: Providers translate 'id' to their native field:
       - ArangoDB: 'id' → '_key'
       - Neo4j: 'id' → 'id' (native)

    2. Edge/Relationship Format:
       Edges use a generic format with separate fields for source/target nodes:
       {
           "from_id": "user123",           # Source node ID (without collection prefix)
           "from_collection": "users",     # Source collection/label name
           "to_id": "record456",           # Target node ID (without collection prefix)
           "to_collection": "records",     # Target collection/label name
           "role": "READER",               # Edge property example
           "type": "PERMISSION",           # Edge property example
           "createdAtTimestamp": 1234567890,
           # ... other edge properties
       }

       Implementation Note: Providers translate to their native format:
       - ArangoDB: Combines into '_from': "users/user123", '_to': "records/record456"
       - Neo4j: Creates relationship with startNode and endNode references

    3. Collection/Label Names:
       Collection names are database-agnostic strings (e.g., "users", "records", "permissions").
       Providers map these to their native concepts (collections in Arango, labels in Neo4j).

    4. Backward Compatibility:
       During transition, providers should handle both old format (with _key, _from, _to)
       and new generic format to ensure smooth migration.
    """

    # The collaborator reaper's org and app locks (common.grant_locks). Off only in the test that shows what they prevent.
    _REAPER_HOLDS_APP_LOCK = True

    #: How ``page_entity_index_source`` orders a connector's records, when it differs from the order this store always used. It is part of the
    #: entity index's pass marker, so a pass saved under another order starts over instead of resuming a cursor that could skip rows.
    ENTITY_INDEX_PAGE_ORDER: str = ""

    async def _stamp_record_group_keys(self, keys: list[str], group_ids: list[str], transaction: str | None) -> None:
        """Give the record groups a generic write named the ``repoKey`` their name derives (see ``common/record_group_stamp``). A provider overrides it."""
        raise NotImplementedError(f"{type(self).__name__} does not stamp the repoKey of a group a generic write names")

    #: Whether the graph write capture wraps this provider's methods (a store a running install can be copied from).
    captures_writes: bool = True

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        # Applied inside out, so the org check runs first and capture records the call it let through.
        stamp_generic_record_group_writes(cls)  # a generic write that sets a record's recordGroupId stamps the group's repoKey
        if cls.captures_writes:
            install_capture(cls)
        instrument_org_methods(cls)  # shadow/enforce check of every org_id argument the class defines itself


    # ==================== Methods callers use that were once only on the concrete providers ====================

    def _normalize_name(self, name: str | None) -> str | None:
        """Normalize a file/folder name to NFC and trim whitespace."""
        if name is None:
            return None
        try:
            return unicodedata.normalize("NFC", str(name)).strip()
        except Exception:
            return str(name).strip()

    def _normalized_name_variants_lower(self, name: str) -> list[str]:
        """Provide lowercase variants for equality comparisons (NFC and NFD)."""
        nfc = self._normalize_name(name) or ""
        try:
            nfd = unicodedata.normalize("NFD", nfc)
        except Exception:
            nfd = nfc
        return [nfc.lower(), nfd.lower()]

    def _generate_upload_message(self, result: dict, upload_type: str) -> str:
        """Generate success message"""
        total_created = result["total_created"]
        folders_created = result["folders_created"]
        failed_files = len(result.get("failed_files", []))
        skipped_files = len(result.get("skipped_files", []))

        message = f"Successfully uploaded {total_created} file{'s' if total_created != 1 else ''} to {upload_type}"

        if folders_created > 0:
            message += f" with {folders_created} new subfolder{'s' if folders_created != 1 else ''} created"

        if failed_files > 0:
            message += f". {failed_files} file{'s' if failed_files != 1 else ''} failed to upload"

        if skipped_files > 0:
            message += f". {skipped_files} file{'s' if skipped_files != 1 else ''} skipped (name already exists)"

        return message + "."

    def _analyze_upload_structure(self, files: list[dict], validation_result: dict) -> dict:
        """
        Analyze folder structure - creates folder hierarchy map based on file paths
        """
        folder_hierarchy = {}  # path -> {name: str, parent_path: str, level: int}
        file_destinations = {}  # file_index -> {type: "root"|"folder", folder_name: str|None, folder_hierarchy_path: str|None}

        for index, file_data in enumerate(files):
            file_path = file_data["filePath"]

            if "/" in file_path:
                # File is in a subfolder - analyze the hierarchy
                path_parts = file_path.split("/")
                folder_parts = path_parts[:-1]

                # Build folder hierarchy
                current_path = ""
                for i, folder_name in enumerate(folder_parts):
                    parent_path = current_path if current_path else None
                    current_path = f"{current_path}/{folder_name}" if current_path else folder_name

                    if current_path not in folder_hierarchy:
                        folder_hierarchy[current_path] = {
                            "name": folder_name,
                            "parent_path": parent_path,
                            "level": i + 1
                        }

                # File goes to the deepest folder
                file_destinations[index] = {
                    "type": "folder",
                    "folder_name": folder_parts[-1],
                    "folder_hierarchy_path": current_path,
                }
            else:
                # File goes to upload target (KB root or parent folder)
                file_destinations[index] = {
                    "type": "root",
                    "folder_name": None,
                    "folder_hierarchy_path": None,
                }

        # Sort folders by level (create parents first)
        sorted_folder_paths = sorted(folder_hierarchy.keys(), key=lambda x: folder_hierarchy[x]["level"])

        # Add parent folder context
        parent_folder_id = None
        if validation_result["upload_target"] == "folder":
            parent_folder_id = validation_result["parent_folder"].get("id") or validation_result["parent_folder"].get("_key")

        return {
            "folder_hierarchy": folder_hierarchy,
            "sorted_folder_paths": sorted_folder_paths,
            "file_destinations": file_destinations,
            "upload_target": validation_result["upload_target"],
            "parent_folder_id": parent_folder_id,
            "summary": {
                "total_folders": len(folder_hierarchy),
                "root_files": len([d for d in file_destinations.values() if d["type"] == "root"]),
                "folder_files": len([d for d in file_destinations.values() if d["type"] == "folder"])
            }
        }

    def _populate_file_destinations(self, folder_analysis: dict, folder_map: dict[str, str]) -> None:
        """Update file destinations with resolved folder IDs"""
        for destination in folder_analysis["file_destinations"].values():
            if destination["type"] == "folder":
                hierarchy_path = destination["folder_hierarchy_path"]
                if hierarchy_path in folder_map:
                    destination["folder_id"] = folder_map[hierarchy_path]

    @abstractmethod
    async def _get_kb_context_for_record(self, record_id: str, transaction: str | None=None, *, raise_on_error: bool=False) -> dict | None:
        """Get KB context for a record."""
        pass

    @abstractmethod
    async def _fetch_existing_file_names_in_parent(self, kb_id: str, parent_folder_id: str | None, transaction: str | None=None, *, raise_on_error: bool=False) -> set[tuple[str, str, str]]:
        """Return (name_lower, mime_type_str, extension_lower) tuples for all non-deleted file"""
        pass

    @abstractmethod
    async def _validate_upload_context(self, kb_id: str, user_id: str, org_id: str, parent_folder_id: str | None=None) -> dict:
        """Unified validation for all upload scenarios"""
        pass

    @abstractmethod
    async def _create_reindex_event_payload(self, record: dict, file_record: dict | None, user_id: str | None=None, request: Optional["Request"]=None, record_id: str | None=None) -> dict:
        """Create reindex event payload"""
        pass

    @abstractmethod
    async def delete_inherit_permissions_relation_record_group(self, record_id: str, record_group_id: str, transaction: str | None=None) -> None:
        """Delete INHERIT_PERMISSIONS edge from record to record group."""
        pass

    @abstractmethod
    async def get_user_apps(self, user_id: str, transaction: str | None=None) -> list:
        """The Apps this user (by graph key) passes the connector gate for, in"""
        pass

    @abstractmethod
    async def delete_all_edges_for_node(self, node_key: str, collection: str, transaction: str | None=None) -> int:
        """Delete all edges connected to a node (both incoming and outgoing)."""
        pass

    @abstractmethod
    async def get_template(self, template_id: str, user_id: str, transaction: str | None=None, *, raise_on_error: bool = False) -> dict | None:
        """The template with the user's access, or None (not there, deleted, no grant). A failed read answers the same unless ``raise_on_error``, which raises the store's error."""
        pass

    @abstractmethod
    async def clone_agent_template(self, template_id: str, transaction: str | None=None) -> str | None:
        """Clone an agent template"""
        pass

    @abstractmethod
    async def get_all_agent_templates(self, user_id: str, transaction: str | None=None, *, raise_on_error: bool = False) -> list[dict]:
        """The live templates the user reaches by their own grant or a team's, with their access. A failed read answers ``[]`` unless ``raise_on_error``, which raises the store's error."""
        pass

    @abstractmethod
    async def update_agent_template(self, template_id: str, template_updates: dict[str, Any], user_id: str, transaction: str | None=None) -> bool | None:
        """Update a template the user owns; False otherwise."""
        pass

    @abstractmethod
    async def delete_agent_template(self, template_id: str, user_id: str, transaction: str | None=None) -> bool | None:
        """Soft-delete a template the user owns; False otherwise."""
        pass

    @abstractmethod
    async def get_all_agents(self, user_id: str, org_id: str, page: int | None=None, limit: int | None=None, search: str | None=None,
                             sort_by: str | None=None, sort_order: str | None=None, is_deleted: bool=False,  # noqa: FBT001, FBT002 - positional, as the stores take it
                             transaction: str | None=None, *, raise_on_error: bool = False) -> list[dict] | dict[str, Any]:
        """The agents the user reaches (own grant or the org's share), searched, sorted and paged (``{agents, totalItems}`` with ``page`` and ``limit``). A failed read answers ``[]`` unless ``raise_on_error``, which raises the store's error."""
        pass

    @abstractmethod
    async def update_agent(self, agent_id: str, agent_updates: dict[str, Any], user_id: str, org_id: str, transaction: str | None=None) -> bool | None:
        """Update an agent the user may edit; False otherwise."""
        pass

    @abstractmethod
    async def delete_agent(self, agent_id: str, user_id: str, org_id: str, transaction: str | None=None) -> bool | None:
        """Soft-delete an agent the user owns; False otherwise."""
        pass

    # ==================== Connection Management ====================

    @abstractmethod
    async def connect(self) -> bool:
        """
        Connect to the database and initialize collections/tables.

        Returns:
            bool: True if connection successful, False otherwise
        """
        pass

    @abstractmethod
    async def disconnect(self) -> bool:
        """
        Disconnect from the database and clean up resources.

        Returns:
            bool: True if disconnection successful, False otherwise
        """
        pass

    @abstractmethod
    async def ensure_schema(self) -> bool:
        """
        Ensure database schema is initialized (collections, graphs, and any
        required seed data). Called at startup by the connector and indexing
        services, so it must be idempotent.

        Returns:
            bool: True if schema was ensured successfully, False otherwise. The connector
            service tries 3 times at startup; if every try returns False it logs one error,
            counts ``graph_schema_not_ensured`` and starts anyway.
        """
        pass

    @abstractmethod
    async def ensure_pipeline_schema(self) -> None:
        """Ensure what the indexing pipeline writes against: the stage-state store with its
        unique key and indexes, and the current record schema where the engine enforces one.

        Idempotent, and safe beside the connector service's ``ensure_schema``: the indexing
        service runs it before consuming because that bootstrap may not have run yet (a first
        start, or an older connector image). Raises when the schema cannot be ensured.
        """

    # ==================== Transaction Management ====================

    @abstractmethod
    def begin_transaction(self, read: list[str], write: list[str], explicit: bool | None = None) -> str:  # noqa: FBT001
        """
        Begin a database transaction.

        Args:
            read (List[str]): Collections/tables to read from
            write (List[str]): Collections/tables to write to
            explicit (bool | None): True asks for a real, all-or-nothing
                transaction where the backend can run statements outside one
                (Neo4j with NEO4J_EXPLICIT_TRANSACTIONS false). None leaves it to
                the backend's own setting. Backends that are always
                transactional ignore it.

        Returns:
            str: Transaction ID
        """
        pass

    @abstractmethod
    async def commit_transaction(self, transaction: str) -> None:
        """Commit a database transaction."""
        pass

    @abstractmethod
    async def rollback_transaction(self, transaction: str) -> None:
        """Roll back a database transaction."""
        pass

    def opens_explicit_transaction(self, explicit: bool | None) -> bool:  # noqa: FBT001
        """Whether ``begin_transaction(explicit=...)`` yields a real,
        all-or-nothing transaction. True unless the caller asked for False;
        Neo4j also consults its own setting."""
        return explicit is not False

    # Whether a read made in an open transaction sees what others committed after it began (PostgreSQL). Where it does
    # not (ArangoDB's snapshot), a caller that must see the present reads outside its transaction.
    transaction_sees_later_commits = False

    # Whether stage states are kept by organization (PostgreSQL).
    stage_states_by_org: bool = False

    def serves(self, method: str) -> bool:
        """Whether this store answers the interface method named ``method``.
        True unless the store refuses it (PostgreSQL raises
        ``NotImplementedInPostgres`` for some): a feature that needs a method
        asks here before it is offered, instead of naming a store."""
        return True

    def is_transient_error(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        """Whether *error* means a rolled-back transaction block can simply
        be re-run (a deadlock, a lock timeout). Backends whose transactions
        cannot guarantee nothing landed answer False. *explicit* is what the
        failed block passed to ``begin_transaction``."""
        return False

    def is_transaction_timeout(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        """Whether *error* means the transaction block ran out of time and was
        rolled back whole, so it can be run again. Apart from
        :meth:`is_transient_error` because an attempt can cost a whole timeout,
        so callers retry it on a smaller budget. Backends with no such timeout,
        or whose transactions cannot guarantee nothing landed, answer False."""
        return False

    def is_write_conflict(self, error: BaseException) -> bool:
        """Whether *error* came from colliding with a concurrent writer (a
        deadlock, a lock timeout, a write-write conflict). Unlike
        :meth:`is_transient_error` it says nothing about what landed, so only
        an idempotent block may be re-run on it."""
        return False

    # ==================== Document Operations ====================

    @abstractmethod
    async def get_document(
        self,
        document_key: str,
        collection: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> dict[str, Any] | None:
        """
        Get a document by its key from a collection.

        Args:
            document_key (str): The document's unique identifier (generic 'id')
            collection (str): Collection/table name
            transaction (Optional[Any]): Optional transaction context
            raise_on_error (bool): Propagate the failure instead of answering
                None. Callers that read None as "this was deleted" must pass
                True, or a graph that cannot be reached reads as a deletion.

        Returns:
            Optional[Dict]: Document data with 'id' field if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_record_by_id(
        self,
        record_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> Optional["Record"]:
        """
        Get record by internal ID (_key) with associated type document (file/mail/etc.).

        Args:
            record_id: Internal record ID (_key)
            transaction: Optional transaction ID
            raise_on_error: Propagate a failed read instead of answering None, so a graph that
                cannot be reached does not read as a missing record. A record that is there but
                will not build into a typed Record is still None: that is not a failed read.

        Returns:
            Optional[Record]: Typed Record instance (FileRecord, MailRecord, etc.) or None
        """
        pass

    @abstractmethod
    async def page_record_ids_by_type(
        self,
        org_id: str,
        record_types: list[str],
        *,
        after_key: str | None = None,
        limit: int = 500,
    ) -> list[str]:
        """Ids of ``org_id``'s non-deleted records whose ``recordType`` is in
        ``record_types``, in key order, after ``after_key``, at most ``limit``.
        For operator backfills that page through one org's records. A zero
        ``limit`` returns no ids.

        Raises:
            ValueError: if ``limit`` is negative.
            Exception: on query failure.
        """
        pass

    @abstractmethod
    async def get_typed_records_batch(
        self,
        record_ids: list[str],
        *,
        raise_on_error: bool = False,
    ) -> dict[str, "Record"]:
        """Batch-fetch typed Record instances for the given record IDs.

        Returns a dict mapping record ID to typed Record (FileRecord,
        TicketRecord, etc.). IDs not found or failing typed construction
        are silently omitted from the result. A query that fails returns an
        empty dict, or raises with ``raise_on_error``.
        """
        pass

    @abstractmethod
    async def get_node_depths_batch(
        self,
        parent_id: str,
        node_ids: list[str],
        max_depth: int = 3,
        parent_type: str | None = None,
    ) -> dict[str, int]:
        """Compute traversal depth for each node relative to a parent.

        For record/folder parents: traverses nodeRelations
        (PARENT_CHILD / ATTACHMENT) edges.

        For recordGroup parents: records belonging to the group are
        level 1; their children via nodeRelations are level 2+.

        For app parents: records directly under the connector's record
        groups are level 1; their children via nodeRelations are level 2+.

        Returns ``{node_id: depth}`` for every reachable node_id.
        Unreachable IDs are omitted.
        """
        pass

    @abstractmethod
    async def get_all_documents(
        self,
        collection: str,
        transaction: str | None = None,
    ) -> list[dict]:
        """
        Get all documents from a collection.

        Args:
            collection: Collection name
            transaction: Optional transaction ID

        Returns:
            List[Dict]: List of all documents in the collection
        """
        pass

    @abstractmethod
    async def get_documents_paginated(
        self,
        collection: str,
        skip: int = 0,
        limit: int = 50,
        filters: dict[str, Any] | None = None,
        sort_field: str | None = None,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
        after_key: str | None = None,
        return_fields: list[str] | None = None,
        conditions: Sequence[Cond] = (),
    ) -> list[dict[str, Any]]:
        """
        Fetch a single page of documents from a collection using database-level
        pagination, so memory usage stays proportional to `limit` regardless of
        total collection size.

        ``after_key`` is a keyset cursor: only documents whose key sorts
        strictly after it are returned. It needs ``sort_field="_key"``. Prefer
        it over ``skip`` for a result set that changes while it is walked.

        Args:
            collection:   Collection / label name.
            skip:         Number of documents to skip (offset).
            limit:        Maximum number of documents to return.
            filters:      Optional equality filters applied as AND conditions.
                          Keys are field names, values are the expected values.
            sort_field:   Optional field to sort by (ascending). When None the
                          database's natural order is used (stable per query but
                          not guaranteed across restarts).
            transaction:  Optional transaction ID.
            raise_on_error: Propagate database errors instead of returning an
                            empty page.
            after_key:    Keyset cursor: only documents whose `_key` sorts
                          after this value are returned. Pass the last `_key`
                          of the previous page together with
                          `sort_field="_key"` and `skip=0` to sweep a large
                          collection without the O(n^2) cost of a growing
                          offset.
            return_fields: Optional list of fields to project (None = whole
                           document). `_key` is always spelled `_key` in the
                           result, whichever backend serves it.
            conditions:   ``Cond`` terms every returned document meets, each as
                          ``conditions.holds`` reads it (``filters`` stays
                          equality only).

        Returns:
            List of document dicts for the requested page (may be shorter than
            `limit` or empty when the collection is exhausted).
        """
        pass

    @abstractmethod
    async def batch_upsert_nodes(
        self,
        nodes: list[dict],
        collection: str,
        transaction: str | None = None,
    ) -> bool | None:
        """
        Batch upsert (insert or update) multiple nodes/documents.

        Args:
            nodes (List[Dict]): List of documents to upsert. Each document should have 'id' field:
                {
                    "id": "user123",           # Generic node identifier
                    "orgId": "org456",
                    # ... other node properties
                }
            collection (str): Collection/table name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[bool]: True if successful, False otherwise, None on error
        """
        pass

    @abstractmethod
    async def ensure_nodes(
        self,
        nodes: list[dict[str, Any]],
        collection: str,
        transaction: str | None = None,
    ) -> None:
        """
        Create each node whose ``id`` does not exist yet; never modify an existing one.

        For shared nodes with derived keys (taxonomy terms, entities): concurrent
        writers of one key neither conflict nor overwrite each other.

        Args:
            nodes (List[Dict]): Documents with an 'id' field, as for batch_upsert_nodes
            collection (str): Collection/table name
            transaction (Optional[Any]): Optional transaction context

        Raises:
            Exception: when a node could not be created for a reason other than
                already existing.
        """
        pass

    @abstractmethod
    async def delete_nodes(
        self,
        keys: list[str],
        collection: str,
        transaction: str | None = None
    ) -> bool:
        """
        Delete multiple nodes/documents by their keys.

        Args:
            keys (List[str]): List of document keys to delete
            collection (str): Collection/table name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            bool: True if successful, False otherwise
        """
        pass

    @abstractmethod
    async def update_node(
        self,
        key: str,
        collection: str,
        node_updates: dict[str, Any],
        transaction: str | None = None
    ) -> bool:
        """
        Update a single node/document.

        Args:
            key (str): Document key to update
            collection (str): Collection/table name
            node_updates (Dict): Fields to update
            transaction (Optional[Any]): Optional transaction context

        Returns:
            bool: True if successful, False otherwise
        """
        pass

    @abstractmethod
    async def write_attempt_start(
        self,
        record_id: str,
        fields: dict[str, Any],
        now: int | None = None,
        transaction: str | None = None,
        *,
        expected: dict[str, Any] | None = None,
    ) -> bool:
        """Write ``fields`` (an already-shaped status write) to the record and start an indexing attempt, in ONE statement.

        The statement decides from the stored record whether this continues the open run or starts a new one
        (``firstQueuedAt``), adds one to ``indexingAttempts`` (or sets it to 1 for a new run), and drops a stored
        ``pageCount`` when ``fields`` carry a ``contentRev`` the record does not hold. Reading the stored record
        where it is written is what keeps a reset that lands between a read and a write from being continued.
        With ``expected`` the write applies only while every field in it still holds its value (``None`` means absent).

        Returns:
            True iff the record exists, holds what was ``expected`` and was written.
        """
        pass

    def takes_custom_sources(self) -> bool:
        """Whether custom sources are offered on this store. Where not, what an organization that has one needs raises
        ``CustomSourcesNotSupported`` and writes nothing."""
        return True

    async def can_open_push_doors(self) -> bool:
        """Whether the store takes a person node with its door fields now, so that one opened can also be closed. Ask
        before opening a door, and open none when False."""
        return True

    async def change_log_head(self, org_id: str) -> int | None:
        """The oldest entry of the bound organisation's change log still to be applied; None when there is none or the
        store keeps no such log."""
        return None

    async def update_node_if_unchanged(
        self,
        key: str,
        collection: str,
        updates: dict[str, Any],
        snapshot: dict[str, Any],
        expected: dict[str, Any],
        transaction: str | None = None,
    ) -> bool:
        """Merge ``updates`` into the node only while it still holds ``expected``, given ``snapshot`` (the node as the caller
        read it a moment ago). A store with a revision per document can refuse the write when the node changed at all since
        the snapshot, with a plain document update and no query; the default is the field-checked write of
        :meth:`update_node_fields_if_match`, one statement on the stores that have no such revision. False is "do not rely
        on this write": the caller falls back to a write that does not need the condition.
        """
        return await self.update_node_fields_if_match(key, collection, updates, expected, transaction)

    @abstractmethod
    async def update_node_if_match(
        self,
        key: str,
        collection: str,
        node: dict,
        match_field: str,
        match_value: Any,  # noqa: ANN401
        transaction: str | None = None,
        *,
        expected: dict[str, Any] | None = None,
    ) -> bool:
        """Write `node` over the existing document only while `match_field`
        still equals `match_value`, and every field in `expected` still holds
        its value (``None`` means absent). One round-trip.

        Used for optimistic concurrency: a caller that last observed
        `updatedAtTimestamp=T` must not clobber a write that already moved
        the timestamp. `batch_upsert_nodes` / `update_node` are unconditional
        and cannot express that. Returns True iff the write applied; False
        if the document is missing or a field no longer matches (the
        document is left unchanged). Does not insert a new document.
        """
        pass

    async def lock_records(self, orgs: dict[str, str], transaction: str | None = None) -> None:
        """Write-lock stored records until the transaction ends; *orgs* maps each record id to the org it must be
        stored for. A record that is missing or stored for another org is neither locked nor created, and nothing
        about a locked record changes. A change somebody else makes is never written over: they wait for the
        transaction (Neo4j, PostgreSQL), or the commit fails with a write conflict and nothing of the transaction is
        kept (ArangoDB, which takes these locks at commit)."""
        raise NotImplementedError

    async def lock_nodes(self, collection: str, node_ids: Collection[str], transaction: str) -> None:
        """Hold these nodes until *transaction* ends, and have what it reads after this call include whatever an earlier
        holder committed. Where a store cannot show it that, the call raises a write conflict
        (``is_write_conflict``) and the caller runs its whole transaction again. Nothing about a node changes but a
        record's ``attrRev`` and ``changedAt`` (the lock is a write), and one that is missing is left out.

        Here: a write of the nodes as they are. It waits for the holder, and the next statement reads what is committed
        by then: Neo4j reads committed data, and a write transaction of PostgreSQL is READ COMMITTED, with a snapshot
        for each statement. ArangoDB reads the state at the transaction's begin, so it has a form of its own."""
        await self.batch_update_nodes([{"_key": i, "id": i} for i in sorted(set(node_ids))], collection, transaction)

    @abstractmethod
    async def batch_update_nodes(
        self,
        nodes: list[dict],
        collection: str,
        transaction: str | None = None,
    ) -> bool | None:
        """
        Batch update multiple existing nodes/documents. Does NOT create new nodes.
        
        This method only updates nodes that already exist in the database.
        If a node doesn't exist, it will be skipped (not created).
        
        This is different from batch_upsert_nodes which creates nodes if they don't exist.
        Use this method in indexing service to ensure records are not accidentally created.

        Args:
            nodes (List[Dict]): List of documents to update. Each document should have 'id' or '_key' field:
                {
                    "id": "user123",           # Generic node identifier
                    "orgId": "org456",
                    # ... other node properties to update
                }
            collection (str): Collection/table name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            bool: True if every input node was found and updated.
            False if any node did not exist (zero or partial matches). Providers log
            how many nodes were updated vs requested; updated document data is not returned.
            Raises on database or validation errors.
        """
        pass

    # ==================== Edge/Relationship Operations ====================

    @abstractmethod
    async def batch_create_edges(
        self,
        edges: list[dict],
        collection: str,
        transaction: str | None = None,
        *,
        count_created: bool = False,
        lock_grants: Sequence[tuple[str, str, str, str]] = (),
        lock_held: set[str] | None = None,
    ) -> bool | int:
        """
        Batch create edges/relationships between nodes. With ``count_created`` it returns how many edges the call created
        (a found edge that was only rewritten is not one) instead of True; ``edge_effects.note_created`` gets their end ids either way.

        A record is never linked to a category, topic or language (``TAXONOMY_EDGE_COLLECTIONS``) that is gone: Neo4j and PostgreSQL
        raise ``TaxonomyNodeGoneError``, for the caller to write the node again and repeat its step. ArangoDB cannot see it here.

        The statement that writes the edges first holds, until the transaction ends, the app locks of ``lock_grants`` (``common.grant_locks``:
        the apps of their targets, in one order), as :meth:`lock_grant_apps` does: a grant costs no statement of its own (the same in
        ``create_edges_if_absent``, ``replace_edges_to`` and ``replace_record_permissions``). ``lock_held``, when given, is the set of the
        apps (and org) whose lock this transaction already holds: their lock write is skipped, and the ones the statement locks are added to it
        after it succeeds. It belongs to one transaction (``GraphTransactionStore``); PostgreSQL ignores it (taking a held advisory lock again costs
        nothing).

        Args:
            edges (List[Dict]): List of edges in generic format:
                {
                    "from_id": "user123",           # Source node ID
                    "from_collection": "users",     # Source collection
                    "to_id": "record456",           # Target node ID
                    "to_collection": "records",     # Target collection
                    # ... additional edge properties
                }
            collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            bool: True if successful, False otherwise
        """
        pass

    @abstractmethod
    async def create_edges_if_absent(
        self,
        edges: list[dict],
        collection: str,
        transaction: str | None = None,
        *,
        count_created: bool = False,
        lock_grants: Sequence[tuple[str, str, str, str]] = (),
        lock_held: set[str] | None = None,
    ) -> int | None:
        """Create the edges that are not there and leave the ones that are untouched. With ``count_created`` it returns how many it created.
        ``lock_grants`` as in :meth:`batch_create_edges`.

        The create-only counterpart of :meth:`batch_create_edges`, which replaces an
        existing edge's properties. For a repair or a re-run that must not reset what
        a live edge already carries (a sync state, a role). Raises on failure.
        *edges* take the same generic format.
        """
        pass

    async def max_edge_generation(
        self,
        edge_collection: str,
        filters: dict[str, Any],
        transaction: str | None = None,
    ) -> int:
        """The highest ``buildGeneration`` among the edges of ``edge_collection`` whose properties equal ``filters`` (0 when none
        carries one): where a repo's build counter must start again when its build state was deleted, so it never goes below
        what its edges already say.

        ``edge_collection`` must be a collection the store maps to relationships (the record links the code graph writes), and the
        keys of ``filters`` only ``source``, ``orgId`` and ``recordGroupId`` (``common.query_shape.MAX_GENERATION_FILTER_KEYS``): the keys
        are written into the statement text, so any other key, or an unmapped collection, raises ``ValueError`` on Neo4j and ArangoDB
        before anything is sent; the values are parameters. A read that fails raises the store's own error (this method has no
        ``raise_on_error``: an unreadable counter must stop the build that asked, never read as 0). A store without the statement
        raises ``NotImplementedError`` (the default), which a caller may read as "nothing to start above"."""
        raise NotImplementedError("max_edge_generation")

    @abstractmethod
    async def batch_upsert_node_relations(
        self,
        edges: list[dict],
        transaction: str | None = None,
        *,
        count_created: bool = False,
        keep_newer: bool = False,
    ) -> bool | int:
        """
        Batch upsert record relation edges.

        Upserts rather than inserts, matching on _from, _to, relationshipType
        and constraintName, so the same edge written twice is one edge while
        two relation types (or two constraints) between the same pair coexist.

        ``keep_newer`` leaves an existing edge as it is when its numeric
        ``buildGeneration`` (a counter, not a clock) is greater than the incoming edge's: a writer
        that lost its lease and writes late must not replace what the next
        owner wrote (an edge that does not exist yet is created either way).

        Args:
            edges: Edge documents with _from, _to, relationshipType and
                optionally constraintName
            transaction: Optional transaction ID
            count_created: return how many edges the call created instead of True (Neo4j and ArangoDB; the
                PostgreSQL store raises NotImplementedError for True)

        Returns:
            bool | int: True if successful, or the number of edges created when ``count_created``

        Raises:
            Exception: propagated from the database on failure
        """
        pass

    @abstractmethod
    async def get_edge(
        self,
        from_id: str,
        from_collection: str,
        to_id: str,
        to_collection: str,
        collection: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> dict | None:
        """
        Get an edge/relationship between two nodes.

        Args:
            from_id (str): Source node ID
            from_collection (str): Source node collection name
            to_id (str): Target node ID
            to_collection (str): Target node collection name
            collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context
            raise_on_error: raise when the read fails, instead of answering None,
                which a caller deciding whether the edge exists would read as "absent"

        Returns:
            Optional[Dict]: Edge data in generic format if found, None otherwise
        """
        pass

    @abstractmethod
    async def delete_edge(
        self,
        from_id: str,
        from_collection: str,
        to_id: str,
        to_collection: str,
        collection: str,
        transaction: str | None = None
    ) -> bool:
        """
        Delete an edge/relationship between two nodes.

        Args:
            from_id (str): Source node ID
            from_collection (str): Source node collection name
            to_id (str): Target node ID
            to_collection (str): Target node collection name
            collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            bool: True if successful, False otherwise
        """
        pass

    @abstractmethod
    async def batch_delete_edges(
        self,
        edges: list[dict],
        collection: str,
        transaction: str | None = None
    ) -> int:
        """
        Batch delete edges/relationships between nodes.

        Args:
            edges (List[Dict]): List of edges in generic format:
                {
                    "from_id": "user123",           # Source node ID
                    "from_collection": "users",     # Source collection
                    "to_id": "record456",           # Target node ID
                    "to_collection": "records",     # Target collection
                }
            collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            int: Number of edges deleted
        """
        pass

    @abstractmethod
    async def delete_edges_from(
        self,
        from_id: str,
        from_collection: str,
        collection: str,
        transaction: str | None = None
    ) -> int:
        """
        Delete all edges originating from a node.

        Args:
            from_id (str): Source node ID
            from_collection (str): Source node collection name
            collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            int: Number of edges deleted
        """
        pass

    @abstractmethod
    async def delete_edges_by_relationship_types(
        self,
        from_id: str,
        from_collection: str,
        collection: str,
        relationship_types: list[str],
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
        keep_address_matched: bool = False,
    ) -> int:
        """
        Delete edges from a node by relationship types.

        Args:
            from_id (str): Source node ID
            from_collection (str): Source node collection name
            collection (str): Edge collection name
            relationship_types (List[str]): List of relationship type values to delete
            transaction (Optional[Any]): Optional transaction context
            raise_on_error (bool): Raise a failure instead of answering 0, which also means
                "nothing to delete"; a caller that writes replacements next needs to tell them apart
            keep_address_matched (bool): Leave the edges that carry ``matchedBy`` (derived from link keys after
                the commit, and owned by that derivation alone)

        Returns:
            int: Number of edges deleted
        """
        pass

    @abstractmethod
    async def delete_edges_to(
        self,
        to_id: str,
        to_collection: str,
        collection: str,
        transaction: str | None = None
    ) -> int:
        """
        Delete all edges pointing to a node.

        Args:
            to_id (str): Target node ID
            to_collection (str): Target node collection name
            collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            int: Number of edges deleted
        """
        pass

    async def replace_edges_to(
        self,
        to_id: str,
        to_collection: str,
        edges: list[dict],
        collection: str,
        transaction: str | None = None,
        *,
        lock_grants: Sequence[tuple[str, str, str, str]] = (),
        lock_held: set[str] | None = None,
    ) -> None:
        """Delete every *collection* edge into the node, then create *edges* (locking as :meth:`batch_create_edges`).

        Concrete by design: a provider with real transactions keeps the two calls.
        Neo4j overrides it with one statement, since with NEO4J_EXPLICIT_TRANSACTIONS
        off a failure after the delete left the node with no edges at all.
        """
        await self.delete_edges_to(to_id, to_collection, collection, transaction)
        if edges:
            await self.batch_create_edges(edges, collection, transaction, lock_grants=lock_grants, lock_held=lock_held)

    async def replace_record_permissions(
        self,
        record_id: str,
        edges: list[dict],
        record_group_id: str | None,
        *,
        inherit: bool,
        transaction: str | None = None,
        lock_grants: Sequence[tuple[str, str, str, str]] = (),
        lock_held: set[str] | None = None,
    ) -> None:
        """Replace the PERMISSION edges into the record and set whether it inherits from its group (locking as :meth:`batch_create_edges`).

        *inherit* true writes the INHERIT_PERMISSIONS edge to *record_group_id*, when
        there is one. False removes the record's inherit edge to every record group,
        so one to a group that can no longer be looked up goes too; its inherit edges
        to a parent record or an app stay. Concrete for the same reason as
        ``replace_edges_to``: on Neo4j a failure between the separate calls left the
        new permissions beside an inherit edge that should have gone.
        """
        await self.replace_edges_to(
            record_id, CollectionNames.RECORDS.value, edges, CollectionNames.PERMISSION.value, transaction, lock_grants=lock_grants,
            lock_held=lock_held,
        )
        if not inherit:
            await self._stop_inheriting_from_record_groups(record_id, transaction)
        elif record_group_id:
            await self.create_inherit_permissions_relation_record_group(record_id, record_group_id, transaction)

    async def _stop_inheriting_from_record_groups(
        self, record_id: str, transaction: str | None
    ) -> None:
        """Remove the record's INHERIT_PERMISSIONS edges to record groups. Must raise when it cannot."""
        await self.delete_edges_between_collections(
            record_id,
            CollectionNames.RECORDS.value,
            CollectionNames.INHERIT_PERMISSIONS.value,
            CollectionNames.RECORD_GROUPS.value,
            transaction,
        )

    async def link_record_to_group(
        self,
        record_id: str,
        record_group_id: str | None,
        *,
        inherit: bool | None,
        leaving_group_id: str | None = None,
        browse_root: bool | None = None,
        transaction: str | None = None,
    ) -> int:
        """Take the record out of *leaving_group_id*, then put it in *record_group_id*.

        Leaving removes its BELONGS_TO and INHERIT_PERMISSIONS edges to that group,
        and the group's hierarchy edge to it. Joining writes BELONGS_TO, and
        INHERIT_PERMISSIONS when *inherit* is true; false removes that edge and None
        leaves it alone. *browse_root* true hangs the record off the group in the
        hierarchy and false removes that edge: a record under a parent record must
        not also hang off its group. None leaves it alone. Either group may be None.
        Neo4j overrides it with one statement: a record that left its group but
        kept the inherit edge stayed readable to the old group's members.

        Returns the number of INHERIT_PERMISSIONS edges removed, counted by the
        deletes themselves, so a caller learns the record lost inherited access
        without reading the edge first.
        """
        removed = 0
        if leaving_group_id:
            await self._delete_record_group_edge(
                record_id, leaving_group_id, CollectionNames.BELONGS_TO.value, transaction
            )
            removed += await self._set_record_group_inheritance(
                record_id, leaving_group_id, transaction, inherit=False
            )
            await self._delete_hierarchy_edge(
                leaving_group_id, CollectionNames.RECORD_GROUPS.value, record_id, transaction
            )
        if record_group_id:
            await self.create_record_group_relation(record_id, record_group_id, transaction)
            if inherit is not None:
                removed += await self._set_record_group_inheritance(
                    record_id, record_group_id, transaction, inherit=inherit
                )
            if browse_root:
                now = get_epoch_timestamp_in_ms()
                await self.batch_create_edges(
                    [{
                        "from_id": record_group_id,
                        "from_collection": CollectionNames.RECORD_GROUPS.value,
                        "to_id": record_id,
                        "to_collection": CollectionNames.RECORDS.value,
                        "relationshipType": RecordRelations.PARENT_CHILD.value,
                        "createdAtTimestamp": now,
                        "updatedAtTimestamp": now,
                    }],
                    CollectionNames.NODE_RELATIONS.value,
                    transaction,
                )
            elif browse_root is False:
                await self._delete_hierarchy_edge(
                    record_group_id, CollectionNames.RECORD_GROUPS.value, record_id, transaction
                )
        return removed

    async def _set_record_group_inheritance(
        self, record_id: str, record_group_id: str, transaction: str | None, *, inherit: bool
    ) -> int:
        if inherit:
            await self.create_inherit_permissions_relation_record_group(record_id, record_group_id, transaction)
            return 0
        return await self._delete_record_group_edge(
            record_id, record_group_id, CollectionNames.INHERIT_PERMISSIONS.value, transaction
        )

    async def _delete_hierarchy_edge(
        self, parent_id: str, parent_collection: str, record_id: str, transaction: str | None
    ) -> None:
        """Remove the hierarchy edge from *parent_id* to the record. Raises when the
        delete fails, where ArangoDB's delete_edge would answer False."""
        await self.batch_delete_edges(
            [{
                "from_id": parent_id,
                "from_collection": parent_collection,
                "to_id": record_id,
                "to_collection": CollectionNames.RECORDS.value,
            }],
            CollectionNames.NODE_RELATIONS.value,
            transaction,
        )

    async def _delete_record_group_edge(
        self, record_id: str, record_group_id: str, collection: str, transaction: str | None
    ) -> int:
        # Not delete_edge: ArangoDB's answers False when the delete fails, so the
        # transaction went on to commit the rest beside an edge that should have gone.
        return await self.batch_delete_edges(
            [{
                "from_id": record_id,
                "from_collection": CollectionNames.RECORDS.value,
                "to_id": record_group_id,
                "to_collection": CollectionNames.RECORD_GROUPS.value,
            }],
            collection,
            transaction,
        )

    @abstractmethod
    async def delete_edges_to_groups(
        self,
        from_id: str,
        from_collection: str,
        collection: str,
        transaction: str | None = None
    ) -> int:
        """
        Delete edges from a node to group nodes.

        Args:
            from_id (str): Source node ID
            from_collection (str): Source node collection name
            collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            int: Number of edges deleted
        """
        pass

    @abstractmethod
    async def delete_edges_between_collections(
        self,
        from_id: str,
        from_collection: str,
        edge_collection: str,
        to_collection: str,
        transaction: str | None = None
    ) -> int:
        """
        Delete edges between a node and nodes in a specific collection.

        Args:
            from_id (str): Source node ID
            from_collection (str): Source node collection name
            edge_collection (str): Edge collection name
            to_collection (str): Target collection name
            transaction (Optional[Any]): Optional transaction context
        """
        pass

    @abstractmethod
    async def delete_nodes_and_edges(
        self,
        keys: list[str],
        collection: str,
        graph_name: str = "knowledgeGraph",
        transaction: str | None = None
    ) -> None:
        """
        Delete nodes and all their connected edges.

        Args:
            keys (List[str]): List of node keys to delete
            collection (str): Collection name
            graph_name (str): Graph name (default: "knowledgeGraph")
            transaction (Optional[Any]): Optional transaction context
        """
        pass

    @abstractmethod
    async def delete_node_if_match(
        self,
        key: str,
        collection: str,
        expected: dict[str, Any],
        graph_name: str = "knowledgeGraph",
        transaction: str | None = None,
    ) -> bool:
        """Delete the node and every edge touching it only while every field in
        ``expected`` still holds its value (``None`` means absent), as one atomic
        unit: the check and the delete cannot be split by another writer.

        Returns:
            True iff this call deleted the node; False when it is missing or a
            field no longer matches (the node and its edges are left unchanged).

        Raises:
            ValueError: when ``expected`` is empty, or for ``records``, whose
                type documents go with them (use ``delete_nodes_and_edges``).
            Exception: on query failure.
        """
        pass

    @abstractmethod
    async def update_edge(
        self,
        from_key: str,
        to_key: str,
        edge_updates: dict,
        collection: str,
        transaction: str | None = None
    ) -> bool:
        """
        Update an edge/relationship.

        Args:
            from_key (str): Source node key
            to_key (str): Target node key
            edge_updates (Dict): Fields to update
            collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            bool: True if successful, False otherwise
        """
        pass

    # ==================== Generic Filter Operations ====================

    @abstractmethod
    async def remove_nodes_by_field(
        self,
        collection: str,
        field_name: str,
        *,
        field_value: str,
        transaction: str | None = None,
    ) -> int:
        """
        Remove nodes from a collection matching a field value.

        Generic method that can be used for any collection and field.

        Args:
            collection (str): Collection name
            field_name (str): Field name to filter on
            field_value (str): Field value to match
            transaction (Optional[Any]): Optional transaction context

        Returns:
            int: Number of nodes removed

        Example:
            # Remove 'anyone' permissions for a file
            await provider.remove_nodes_by_field("anyone", "file_key", field_value=file_key)
        """
        pass

    @abstractmethod
    async def get_edges_to_node(
        self,
        node_id: str,
        edge_collection: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """
        Get all edges pointing to a specific node.

        Generic method that works with any edge collection.

        Args:
            node_id (str): Full node ID (e.g., "records/123")
            edge_collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context
            raise_on_error (bool): Raise a failed read instead of logging it and
                returning ``[]``, for callers that must tell "no edges" from
                "could not look".

        Returns:
            List[Dict]: List of edge documents
        """
        pass

    @abstractmethod
    async def get_edges_from_node(
        self,
        node_id: str,
        edge_collection: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """
        Get all edges originating from a specific node.

        Generic method that works with any edge collection.

        Args:
            node_id (str): Source node ID (e.g., "groups/123")
            edge_collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            List[Dict]: List of edge documents
        """
        pass

    @abstractmethod
    async def get_edges_from_node_with_target_name(
        self,
        node_id: str,
        edge_collection: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """
        Get all edges originating from a node with target node names.

        Generic method that works with any edge collection.

        Args:
            node_id (str): Source node ID (e.g., "groups/123")
            edge_collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context
            raise_on_error (bool): Raise a failed read instead of returning []

        Returns:
            List[Dict]: List of edge documents enriched with target name
        """
        pass

    @abstractmethod
    async def get_neighbors_by_relationship_types(
        self,
        node_key: str,
        node_collection: str,
        relationship_types: list[str],
        direction: str,
        limit: int = 25,
        transaction: str | None = None
    ) -> list[dict[str, Any]]:
        """
        Walk one hop from a node along edges of the given relationship types.

        Endpoints may live in a different collection than the anchor -- a code
        symbol can call a whole file -- so each result names its own collection
        rather than assuming the anchor's.

        Args:
            node_key (str): Anchor node key
            node_collection (str): Anchor node collection name
            relationship_types (List[str]): Relationship type values to follow
            direction (str): "outbound" (anchor is _from) or "inbound" (anchor is _to)
            limit (int): Maximum neighbours to return
            transaction (Optional[str]): Optional transaction context

        Returns:
            List[Dict]: One dict per neighbour with keys ``collection``, ``key``,
                ``relationshipType``, ``sourceLineNumber``, ``sourceColumnNumber``
                and ``provenance``.
        """
        pass

    @abstractmethod
    async def get_neighbors_for_nodes_by_relationship_types(
        self,
        node_keys: list[str],
        node_collection: str,
        relationship_types: list[str],
        direction: str,
        limit: int = 5000,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
        after: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Walk one hop from many nodes at once along the given relationship types.

        The batched sibling of ``get_neighbors_by_relationship_types``, for
        breadth-first search: one query per frontier level instead of one per
        node. Each row names the anchor it came from and the direction it was
        traversed, which a caller reconstructing a path needs.

        Args:
            node_keys (List[str]): Anchor node keys (one frontier)
            node_collection (str): Collection the anchors live in
            relationship_types (List[str]): Relationship type values to follow
            direction (str): "outbound", "inbound", or "any"
            limit (int): Maximum rows to return across the whole frontier
            after (Optional[str]): Keyset paging. ``None`` keeps the unordered
                single query. Any string (``""`` for the first page) returns rows
                in ascending ``cursor`` order whose ``cursor`` is greater than it;
                pass the last row's ``cursor`` to get the next page.
            transaction (Optional[str]): Optional transaction context

        Returns:
            List[Dict]: One dict per edge with keys ``anchorKey``, ``collection``,
                ``key``, ``direction`` ("outbound" / "inbound", relative to the
                anchor), ``relationshipType``, ``sourceLineNumber``,
                ``sourceColumnNumber`` and ``provenance``.
        """
        pass

    @abstractmethod
    async def get_related_node_field(
        self,
        node_id: str,
        edge_collection: str,
        target_collection: str,
        field_name: str,
        direction: str = "inbound",
        transaction: str | None = None
    ) -> list[dict]:
        """
        Get a specific field from related nodes.

        Generic method to get specific fields from related nodes.

        Args:
            node_id (str): Full node ID to start from
            edge_collection (str): Edge collection to traverse
            target_collection (str): Target node collection
            field_name (str): Field to extract from related nodes
            direction (str): "inbound" or "outbound"
            transaction (Optional[Any]): Optional transaction context

        Returns:
            List[Any]: List of field values from related nodes
        """
        pass

    # ==================== Query Operations ====================

    @abstractmethod
    async def execute_query(
        self,
        query: str,
        bind_vars: dict | None = None,
        transaction: str | None = None,
        timeout_seconds: float | None = None,
    ) -> list[dict] | None:
        """
        Execute a database-specific query (AQL for ArangoDB, Cypher for Neo4j).

        Args:
            query (str): Query string in database-specific language
            bind_vars (Optional[Dict]): Query parameters/variables
            transaction (Optional[Any]): Optional transaction context
            timeout_seconds: Optional server-side limit; the server stops the
                query past it (outside a transaction)

        Returns:
            Optional[List[Dict]]: Query results if successful, None otherwise
        """
        pass

    @abstractmethod
    async def get_nodes_by_filters(
        self,
        collection: str,
        filters: dict[str, Any],
        return_fields: list[str] | None = None,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """
        Get nodes from a collection matching multiple field filters.

        Generic method to query nodes by any combination of fields.

        Args:
            collection (str): Collection name
            filters (Dict[str, Any]): Dictionary of field_name: value pairs to filter on
            return_fields (Optional[List[str]]): Optional list of fields to return (None = all fields)
            transaction (Optional[Any]): Optional transaction context
            raise_on_error (bool): Raise a failed read instead of returning []

        Returns:
            List[Dict]: List of matching node documents
        """
        pass

    @abstractmethod
    async def filter_linked_record_ids(
        self,
        record_ids: list[str],
        transaction: str | None = None,
    ) -> list[str]:
        """
        The ids among ``record_ids`` that still hang in the hierarchy: a belongsTo edge to a
        record group, or a parent record above them (a PARENT_CHILD or ATTACHMENT record
        relation). A record a full sync no longer saw is unlinked and has neither; a step that
        grants access across all of a connector's records uses this to leave it unreadable.

        A failed query raises.
        """
        raise NotImplementedError()

    @abstractmethod
    async def get_nodes_by_field_in(
        self,
        collection: str,
        field_name: str,
        field_values: list[Any],
        return_fields: list[str] | None = None,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """
        Get nodes from a collection where a field value is in a list.

        Generic method for IN queries.

        Args:
            collection (str): Collection name
            field_name (str): Field name to filter on
            field_values (List[Any]): List of values to match
            return_fields (Optional[List[str]]): Optional list of fields to return
            transaction (Optional[Any]): Optional transaction context
            raise_on_error (bool): Raise a failed query instead of logging it
                and returning ``[]``, for callers that must tell "no such
                nodes" from "could not look".

        Returns:
            List[Dict]: List of matching node documents
        """
        pass

    @abstractmethod
    async def get_nodes_by_field_prefix(
        self,
        collection: str,
        field_name: str,
        prefix: str,
        filters: dict[str, Any] | None = None,
        limit: int = 400,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
        return_fields: list[str] | None = None,
    ) -> list[dict]:
        """Get nodes whose field starts with a prefix; only *return_fields* when given. A filter value of None matches a field that is absent or null."""
        pass

    @abstractmethod
    async def search_nodes_by_field_terms(
        self,
        collection: str,
        field_name: str,
        terms: list[str],
        filters: dict[str, Any] | None = None,
        limit: int = 400,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """Get nodes whose field contains any search term."""
        pass

    @abstractmethod
    async def delete_edges_touching_nodes(
        self,
        node_keys: list[str],
        node_collection: str,
        edge_collection: str,
        transaction: str | None = None,
    ) -> int:
        """Delete edges whose source or target is one of the given nodes."""
        pass

    @abstractmethod
    async def get_edge_rollup_by_file_prefix(
        self,
        org_id: str,
        file_path_prefix: str,
        relationship_types: list[str],
        direction: str,
        connector_id: str,
        limit: int = 100000,
        transaction: str | None = None,
    ) -> list[dict]:
        """Aggregate code-graph edges between files under a path prefix.

        ``connector_id`` is required: file paths are repo-relative, so an
        unscoped rollup would merge ``backend/`` from two repos into one bucket.
        """
        pass

    @abstractmethod
    async def get_file_paths_for_records(
        self,
        org_id: str,
        record_ids: list[str],
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> dict[str, CodeFileInfo]:
        """Return code-file info (path + referencedNames) for each requested record."""
        pass

    async def get_code_file_ids(self, org_id: str, record_group_id: str) -> list[str]:
        """The record ids of every code file of one repository (its record group), in no order; one with no blocks and one in the
        trash are among them.

        Read once per edge build, so it costs the repository's records, not the organisation's code files: every store reads it by
        its index on the organisation and the record group. On Neo4j that index holds only records with an ``indexingStatus``, which
        every write of a record sets. A failed read raises: an empty answer would unbind every import.
        """
        rows = await self.get_nodes_by_filters(
            CollectionNames.RECORDS.value,
            {"orgId": org_id, "recordGroupId": record_group_id, "recordType": RecordTypes.CODE_FILE.value},
            return_fields=["_key"],
            raise_on_error=True,
        )
        return [row["_key"] for row in rows if row.get("_key")]

    @abstractmethod
    async def find_blocks_by_external_ref_prefix(
        self,
        org_id: str,
        connector_id: str,
        prefixes: list[str],
        limit: int,
        record_group_ids: list[str] | None = None,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
        after_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """The connector's code blocks (in *record_group_ids*, when given) with an ``externalRefs`` entry
        (``specifier:name``) starting with any of *prefixes*, in ``_key`` order, at most *limit*, each with its
        ``externalRefs``. The groups filter before the limit applies. *after_key* is a keyset cursor: only
        blocks whose key sorts strictly after it, in the same order."""
        pass

    @abstractmethod
    async def find_uncalled_blocks(
        self,
        org_id: str,
        connector_id: str,
        record_ids: list[str],
        kinds: list[str],
        relations: list[str],
        limit: int,
        after_key: str | None = None,
        uncounted_caller_records: list[str] | None = None,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Blocks of *kinds* in *record_ids* with no inbound code edge of *relations*, in ``_key`` order after
        *after_key*: ``(page, next after_key or None)``.

        An edge from a block of one of *uncounted_caller_records* (or from that record itself) does not count, so
        a caller the reader may not see neither hides a block nor reveals itself. The anti-join runs in the
        database, so a caller ranks a whole scope instead of a scanned sample.
        """
        pass

    @abstractmethod
    async def get_edges_by_target_keys(
        self,
        target_keys: list[str],
        edge_collection: str,
        filters: dict[str, Any] | None = None,
        return_field: str = "_from",
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[str]:
        """Return distinct edge fields for edges targeting the given nodes."""
        pass

    @abstractmethod
    async def delete_edges_by_source_keys(
        self,
        source_keys: list[str],
        edge_collection: str,
        filters: dict[str, Any] | None = None,
        transaction: str | None = None,
        exclude: dict[str, Any] | None = None,
        older_than: dict[str, int] | None = None,
    ) -> int:
        """Delete filtered edges originating from any requested node.

        ``exclude`` keeps the edges whose field holds that value; an edge
        without the field is not kept. ``older_than`` deletes only edges whose
        numeric field is below the given value (an edge without the field
        qualifies): a delete that must not reach edges a newer build wrote. It takes one property: more than one raises
        ``ValueError`` on every store (the bound is a test of the edge's own row, read again once a competing write's lock is
        released).

        Raises:
            ValueError: ``older_than`` names more than one property, or a filter or property name is not a plain name.
            Exception: on query failure, including a write conflict with a concurrent writer (the caller decides whether it lost its lease).
        """
        pass

    @abstractmethod
    async def count_nodes_by_filters(
        self,
        collection: str,
        filters: dict[str, Any] | None = None,
        in_filters: dict[str, list[Any]] | None = None,
        transaction: str | None = None,
    ) -> int:
        """Count nodes matching equality and membership filters."""
        pass

    @abstractmethod
    async def has_nodes_by_filters(
        self,
        collection: str,
        filters: dict[str, Any] | None = None,
        in_filters: dict[str, list[Any]] | None = None,
        transaction: str | None = None,
    ) -> bool:
        """Return whether any node matches equality and membership filters."""
        pass

    @abstractmethod
    async def get_nodes_updated_since(
        self,
        collection: str,
        timestamp_field: str,
        since: int,
        filters: dict[str, Any] | None = None,
        return_fields: list[str] | None = None,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """Get nodes whose timestamp field is greater than the given value."""
        pass


    @abstractmethod
    async def get_child_record_ids_by_relation_type(
        self,
        record_id: str,
        relation_type: str,
        transaction: Optional[str] = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        Get record _keys of all records that have an edge pointing TO this record
        with the given relation type (e.g. child tables that reference this table via FOREIGN_KEY).

        Args:
            record_id (str): Record _key (vertex id)
            relation_type (str): Edge relation type (e.g. RecordRelations.FOREIGN_KEY.value)
            transaction (Optional[str]): Optional transaction context
            limit (int | None): At most this many edges (all when None)

        Returns:
            List[Dict[str, Any]]: List of dicts with record_id and FK metadata (childTable, sourceColumn, targetColumn).
        """
        pass

    @abstractmethod
    async def get_parent_record_ids_by_relation_type(
        self,
        record_id: str,
        relation_type: str,
        transaction: Optional[str] = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        Get record _keys of all records that this record has an edge pointing TO
        with the given relation type (e.g. parent tables that this table references via FOREIGN_KEY).

        Args:
            record_id (str): Record _key (vertex id)
            relation_type (str): Edge relation type (e.g. RecordRelations.FOREIGN_KEY.value)
            transaction (Optional[str]): Optional transaction context
            limit (int | None): At most this many edges (all when None)

        Returns:
            List[Dict[str, Any]]: List of dicts with record_id and FK metadata (parentTable, sourceColumn, targetColumn).
        """
        pass

    async def get_node_relations_batch(
        self,
        record_ids: list[str],
        relation_types: list[str],
        transaction: Optional[str] = None,
        limit_per_direction: int | None = None,
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """Edges for many records and relation types at once.

        ``limit_per_direction`` caps the parents and the children kept per record,
        so a hit with thousands of attachments costs a bounded read. Which edges
        survive the cap is unspecified.

        Returns {record_id: {"parents": [...], "children": [...]}} where the two
        lists hold what `get_parent_record_ids_by_relation_type` and
        `get_child_record_ids_by_relation_type` return, each entry additionally
        carrying `relationType`.

        Concrete by design: this default preserves behaviour for providers that
        have not specialised it. Overriding it with a single query is what makes
        it worth calling -- the default still costs one query per record per
        relation type per direction.

        Those queries are issued concurrently. Awaiting them in place would make
        an unspecialised provider slower than the per-record code this replaced,
        which gathered the same calls; a caller must not lose latency by moving
        to the batch API. At most ``GRAPH_FANOUT_CONCURRENCY`` run at once, so a
        page of hits does not open a burst of new database connections.
        """
        jobs = [
            (record_id, relation_type, outgoing)
            for record_id in record_ids
            for relation_type in relation_types
            for outgoing in (True, False)
        ]

        async def fetch(record_id: str, relation_type: str, *, outgoing: bool) -> list[dict[str, Any]]:
            call = (
                self.get_parent_record_ids_by_relation_type
                if outgoing
                else self.get_child_record_ids_by_relation_type
            )
            return await call(record_id, relation_type, transaction, limit=limit_per_direction)

        results = await gather_with_concurrency(
            GRAPH_FANOUT_CONCURRENCY,
            *[fetch(rid, rel, outgoing=out) for rid, rel, out in jobs],
            return_exceptions=True,
        )

        out: dict[str, dict[str, list[dict[str, Any]]]] = {
            record_id: {"parents": [], "children": []} for record_id in record_ids
        }
        for (record_id, relation_type, outgoing), edges in zip(jobs, results):
            if isinstance(edges, BaseException):
                # One failing pair must not cost the caller every other edge.
                continue
            bucket = out[record_id]["parents" if outgoing else "children"]
            for edge in edges or []:
                if not isinstance(edge, Mapping):
                    continue
                if limit_per_direction is not None and len(bucket) >= limit_per_direction:
                    break
                bucket.append({**edge, "relationType": relation_type})
        return out

    @abstractmethod
    async def get_virtual_record_ids_for_record_ids(
        self,
        record_ids: list[str],
        transaction: Optional[str] = None,
        *,
        raise_on_error: bool = False,
    ) -> dict[str, str]:
        """
        Resolve record _keys to virtualRecordIds (e.g. to fetch blob for child records).

        Args:
            record_ids (List[str]): List of record _keys
            transaction (Optional[str]): Optional transaction context
            raise_on_error (bool): Raise a failed read instead of answering that there is none.

        Returns:
            Dict[str, str]: Mapping record_id -> virtual_record_id
        """
        pass

    # ==================== Record Operations ====================
    @abstractmethod
    async def get_record_by_path(
        self,
        connector_id: str,
        path: list[str],
        external_record_group_id: str,
        transaction: str | None = None
    ) -> dict | None:
        """
        Get a record by its file path.

        Args:
            connector_id (str): Connector ID
            path (list[str]): Record names from a top-level record of the group down to this one
            external_record_group_id (str): External Record group ID
            transaction (str | None): Optional transaction context

        Returns:
            dict | None: The stored document (not a Record) if found, None otherwise

        Raises:
            GraphQueryError: The lookup could not be read, so None would be a guess.
        """
        pass

    @abstractmethod
    async def get_records_by_file_path(
        self,
        connector_id: str,
        path: str,
        transaction: str | None = None,
    ) -> list['Record']:
        """
        Get the records of a connector whose file node stores exactly ``path``, trashed or not.

        For sources that report a delete by path only (Dropbox gives no id for a
        deleted entry); a record already in the trash goes too when its item does.
        Several records can share a path when the source has more than one
        namespace, so every match is returned and the caller decides.

        Raises:
            GraphQueryError: The lookup could not be read, so an empty list would be a guess.
        """
        pass

    @abstractmethod
    async def get_record_by_external_id(
        self,
        connector_id: str,
        external_id: str,
        transaction: str | None = None,
        visibility: RecordVisibility = RecordVisibility.LIVE,
        *,
        raise_on_error: bool = False,
    ) -> Optional['Record']:
        """
        Get a record by its external ID from the source system.

        Connector sync passes ``ALL``: it decides between creating and updating
        on this answer, so hiding a trashed record would mint a duplicate.

        Args:
            connector_id (str): Connector ID
            external_id (str): External record ID
            transaction (Optional[Any]): Optional transaction context
            visibility: ``LIVE`` (default) leaves out records in the trash,
                ``DELETED`` returns only those, ``ALL`` returns both.
            raise_on_error (bool): Let the lookup's own error out instead of
                wrapping it in GraphQueryError

        Returns:
            Optional['Record']: Record data if found, None otherwise. None means
                there is no such record - never that the lookup failed.

        Raises:
            GraphQueryError: The lookup could not be read; with
                ``raise_on_error=True``, the error the lookup raised instead.
                Callers act on None by creating the record or concluding it
                was deleted, so a failure reported as None would become a
                duplicate record or a deletion that never happened.
        """
        pass

    async def get_records_by_connector_external_ids(
        self,
        connector_id: str,
        external_ids: list[str],
        transaction: str | None = None,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> dict[str, 'Record']:
        """``get_record_by_external_id`` for many external ids of one connector:
        ``{external id: Record}`` for those that exist. A backend that can read
        them in one query overrides this; the default reads them one by one.

        Raises:
            GraphQueryError: A lookup could not be read. A missing key means
                there is no such record, never that the lookup failed.
        """
        found: dict[str, Record] = {}
        for external_id in dict.fromkeys(external_ids):
            record = await self.get_record_by_external_id(connector_id, external_id, transaction, visibility)
            if record is not None:
                found[external_id] = record
        return found

    @abstractmethod
    async def get_records_by_external_ids(
        self,
        org_id: str,
        external_record_ids: list[str],
        connector_names: list[str],
    ) -> list[dict[str, str]]:
        """The org's records, not deleted, that index one of these external
        items through one of these connector kinds: one query for the batch.

        Returns:
            One ``{"id", "externalRecordId", "connectorName"}`` per record; an
            item indexed by several connector instances has several.

        Raises:
            GraphQueryError: The lookup could not be read. An empty answer
                means "no indexed copy", which callers act on.
        """
        pass

    @abstractmethod
    async def find_slack_burst_record_by_ts(
        self,
        connector_id: str,
        channel_id: str,
        ts: str,
        transaction: Optional[str] = None,
    ) -> Optional['Record']:
        """
        Find the Slack burst MessageRecord whose startTs <= ts <= endTs for the
        given connector and channel.

        Args:
            connector_id: The connector instance ID.
            channel_id: The Slack channel (externalGroupId) to scope the search.
            ts: The message timestamp to look up.
            transaction: Optional ArangoDB transaction ID.

        Returns:
            The matching MessageRecord, or None if not found.
        """
        pass

    @abstractmethod
    async def get_slack_message_records_in_span(
        self,
        connector_id: str,
        external_group_id: str,
        start_ms: int,
        end_ms: int,
        transaction: Optional[str] = None,
    ) -> list['Record']:
        """The live MESSAGE records of one Slack channel or thread group whose span
        lies inside ``[start_ms, end_ms]``: ``sourceCreatedAtTimestamp >= start_ms``
        and ``sourceLastModifiedTimestamp <= end_ms``. A record missing either time
        does not state its span and is not returned. Base records, oldest first.

        Raises:
            GraphQueryError: The records could not be read. The Slack connector
                deletes what this returns and a later read no longer holds, so a
                failed read must not answer "none".
        """
        pass

    @abstractmethod
    async def get_record_by_external_revision_id(
        self,
        connector_id: str,
        external_revision_id: str,
        transaction: str | None = None,
        *,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> Optional['Record']:
        """
        Get a record by its external revision ID (e.g., etag for S3).

        Args:
            connector_id (str): Connector ID
            external_revision_id (str): External revision ID (e.g., etag)
            transaction (Optional[Any]): Optional transaction context
            visibility: LIVE by default. Rename detection must not match a
                record in the trash: after a hard delete there would be no
                record to match, so the renamed item is a new record.

        Returns:
            Optional[Record]: Record data if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_record_key_by_external_id(
        self,
        external_id: str,
        connector_id: str,
        transaction: str | None = None
    ) -> str | None:
        """
        Get a record's internal key by its external ID.

        Args:
            external_id (str): External record ID
            connector_id (str): Connector ID
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[str]: Record key if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_records_by_status(
        self,
        org_id: str,
        connector_id: str,
        status_filters: list[str] | None,
        limit: int | None = None,
        offset: int = 0,
        transaction: str | None = None,
        record_group_id: str | None = None,
        is_placeholder: bool | None = None,  # noqa: FBT001
        after_key: str | None = None,
        exclude_statuses: list[str] | None = None,
        visibility: RecordVisibility = RecordVisibility.LIVE,
        status_field: str = "indexingStatus",
    ) -> list['Record']:
        """
        Get records by their indexing status.

        Args:
            org_id (str): Organization ID
            connector_id (str): Connector ID
            status_filters (Optional[List[str]]): List of status values to filter by.
                        A None or empty list returns records regardless of status.
            limit (Optional[int]): Maximum number of records to return
            offset (int): Must be 0. A listing pages by after_key; an offset re-reads every earlier page, and a provider raises ValueError for one.
            transaction (Optional[Any]): Optional transaction context
            record_group_id (Optional[str]): Scope results to a specific record group
            is_placeholder (Optional[bool]): Filter on placeholder flag - True returns only 
                        stubs, False excludes them, None ignores the flag
            after_key (Optional[str]): Keyset cursor - return only records whose key
                        sorts strictly after this value. Prefer this over offset when
                        paginating a result set that mutates while being iterated.
            exclude_statuses (Optional[List[str]]): Status values to exclude, applied
                        on top of status_filters.
            visibility: ``LIVE`` (default) leaves out records in the trash,
                ``DELETED`` returns only those, ``ALL`` returns both.
            status_field (str): The status field ``status_filters`` applies to:
                ``indexingStatus`` (default) or ``extractionStatus`` (a stage
                retry selects on the latter). ``exclude_statuses`` always
                applies to ``indexingStatus``.

        Returns:
            list[Record]: Typed records matching the filters, sorted by key.
                An empty list means no record matched - never that the query failed.

        Raises:
            GraphQueryError: The listing could not be read (database unreachable,
                malformed query, expired transaction). Callers must not treat this
                as "no matching records".
        """  # noqa: W291
        pass

    @abstractmethod
    async def get_app_needing_vector_membership_backfill(
        self,
        transaction: str | None = None,
    ) -> dict | None:
        """Return one app whose vector points still need connectorIds/recordGroupIds.

        Selects documents where ``vectorMembershipBackfilled`` is missing or false
        and ``status`` is not ``DELETING``.
        """
        pass

    @abstractmethod
    async def get_records_pending_duplicate_reconcile(
        self,
        due_before_ms: int,
        limit: int,
        transaction: str | None = None,
    ) -> list[dict]:
        """Up to ``limit`` records whose ``duplicateReconcilePending`` flag is
        set and whose ``duplicateReconcileDueAt`` (missing counts as 0) is
        before ``due_before_ms``: primaries whose handler left the reconcile
        undone. See ``app.modules.indexing.duplicate_reconcile``.

        Returns:
            ``[{"_key", "orgId", "duplicateReconcileAttempts", "duplicateReconcileDueAt"}]``. The read spans
            every organisation (the caller runs it under a system context); ``orgId`` is the organisation
            the follow-up for that row runs under.

        Raises:
            Exception: on query failure.
        """
        pass

    async def update_nodes_fields_if_match(
        self,
        collection: str,
        rows: list[tuple[str, dict[str, Any], dict[str, Any]]],
        transaction: str | None = None,
    ) -> list[str]:
        """``update_node_fields_if_match`` for many nodes: each row is
        ``(key, updates, expected)``. Returns the keys whose write applied.

        The default issues one call per row; Neo4j and ArangoDB override it with
        a single statement. A row whose expectation no longer holds is left
        unchanged, which is a normal outcome, not an error.
        """
        applied: list[str] = []
        for key, updates, expected in rows:
            if await self.update_node_fields_if_match(
                key, collection, updates, expected, transaction
            ):
                applied.append(key)
        return applied

    @abstractmethod
    async def update_node_fields_if_match(
        self,
        key: str,
        collection: str,
        updates: dict[str, Any],
        expected: dict[str, Any],
        transaction: str | None = None,
        *,
        clock_at_most: float | None = None,
        unset: Sequence[str] = (),
    ) -> bool:
        """Merge ``updates`` into the node only while every field in
        ``expected`` still holds its value (``None`` means absent), in one
        statement. Unlike ``update_node_if_match`` the document is merged,
        not replaced. A ``None`` in ``updates`` removes or nulls the field,
        as the store does (with ``unset`` given, a ``None`` in ``updates`` removes it).
        ``clock_at_most`` (epoch seconds): also only while the store's own
        clock (`store_time`), read by the statement as it writes, is not past
        it, so a value computed from an earlier read of that clock is never
        written later than the caller allowed. ``unset`` names fields the same
        write removes (the attribute is gone, never left null: an older strict
        schema rejects a stored null it does not list); with ``unset`` given, a
        ``None`` in ``updates`` removes its field in that write too.

        Returns:
            True iff the write applied.

        Raises:
            ValueError: when ``expected`` is empty.
            Exception: on query failure.
        """
        pass

    async def update_node_fields_if(
        self,
        key: str,
        collection: str,
        updates: dict[str, Any],
        conditions: Sequence[Cond],
        transaction: str | None = None,
        *,
        unset: Sequence[str] = (),
    ) -> bool:
        """Merge ``updates`` into the node only while every condition holds, in
        one statement; ``unset`` names fields the same write removes (never left
        null). ``update_node_fields_if_match`` with named operators
        (``Cond``, see ``conditions.py``) instead of
        equality only, so "unset or not newer than" can be asked. A ``None`` in
        ``updates`` removes or nulls the field.

        Returns:
            True iff the write applied.

        Raises:
            ValueError: when ``conditions`` is empty.
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    # ---- generic cleanup primitives: a cleanup rule lives once, in ``common/`` or its service, on top of these --------

    async def keys_with_edges(
        self,
        collection: str,
        keys: list[str],
        *,
        match: Sequence[EdgeSpec] = (EdgeSpec(),),
        ignore: Sequence[EdgeSpec] = (),
        transaction: str | None = None,
    ) -> set[str]:
        """Those of ``keys`` (nodes of ``collection``) with at least one edge that matches a ``match`` spec and no
        ``ignore`` spec (``EdgeSpec.matches``). ``EdgeSpec()`` is any edge of any edge collection.

        Raises:
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    async def edge_neighbors(
        self,
        collection: str,
        keys: list[str],
        *,
        match: EdgeSpec,
        transaction: str | None = None,
    ) -> dict[str, list[str]]:
        """``{key: [the other end's "collection/key", ...]}`` over the edges of ``keys`` that ``match`` (a key with no
        such edge is left out).

        Raises:
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    async def delete_nodes_if(
        self,
        collection: str,
        keys: list[str],
        *,
        conditions: Sequence[Cond] = (),
        unless_edges: Sequence[EdgeSpec] = (),
        ignore_edges: Sequence[EdgeSpec] = (),
    ) -> list[str]:
        """Delete those of ``keys`` that still meet every condition and have no edge in ``unless_edges`` (minus
        ``ignore_edges``), each with every edge around it, as one unit; the check is made in the statement that
        deletes, so a write that lands between a caller's read and this call is seen. Returns the deleted keys.

        Nodes only: a record's type document is not followed (``delete_nodes_and_edges`` does that). What a store keeps
        as part of a node goes with it (on Neo4j a taxonomy node's alias nodes that no other node uses).

        Concurrency: a write committed before the statement starts is seen. An edge whose transaction commits while
        the statement runs is not seen on every store: Neo4j locks the node, so it is; PostgreSQL removes such an edge
        with the node's other edges when it has committed by then, and leaves it dangling otherwise; ArangoDB may leave
        it dangling. Callers delete only nodes nothing should still be linking (an orphan, a source left with no
        limit); the next write of the linking side repairs what that window leaves.

        Raises:
            NotImplementedError: from a provider without it.
            Exception: on query failure (nothing is deleted).
        """
        raise NotImplementedError

    async def update_nodes_if(
        self,
        collection: str,
        updates_by_key: Mapping[str, Mapping[str, Any]],
        conditions: Sequence[Cond],
    ) -> list[str]:
        """The batch form of ``update_node_fields_if``: merge each node's own updates into it while every condition
        holds on that node, checked in the statement that writes. A ``None`` in an update removes the field. Returns
        the updated keys.

        Raises:
            ValueError: when ``conditions`` is empty.
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    async def get_nodes_to_compare_and_set(self, collection: str, keys: Sequence[str]) -> list[dict]:
        """The nodes of ``keys`` (a missing one is left out), each read whole: every field comes from one committed write,
        so a value computed from the node and checked by :meth:`compare_and_set_nodes` on a field it carries is computed
        from the version that field names. A store whose single-node read is already one snapshot (an ArangoDB document,
        a PostgreSQL row) needs nothing more than this default.

        Raises:
            Exception: on query failure (an outage is not "no such node").
        """
        return await self.get_nodes_by_field_in(collection, "_key", list(keys), raise_on_error=True)

    async def compare_and_set_nodes(
        self,
        collection: str,
        field: str,
        rows: Sequence[tuple[str, Mapping[str, Any], Any]],
    ) -> list[str]:
        """For each ``(key, updates, expected)``: merge ``updates`` into the node while its ``field`` still holds
        ``expected`` (``None``: absent or null), checked in the statement that writes, so of two writers that read the
        same value one applies and the other is refused. A ``None`` in an update removes the field. Rows of one call are
        written in one statement. Returns the keys written; a refused or missing node is left out.

        A ``records`` node written here bumps ``attrRev`` and sets ``changedAt`` from the store's clock in the same
        statement, as every write of a record does (``app/modules/attributes/claims.py``), so ``updates`` never names them.

        Raises:
            ValueError: when ``updates`` names ``attrRev`` or ``changedAt``.
            NotImplementedError: from a provider without it.
            Exception: on query failure (nothing is written).
        """
        raise NotImplementedError

    async def read_deletion_log(self, org_id: str, *, since_ms: int, limit: int,
                                after_row: str | None = None) -> list[dict[str, Any]]:
        """The deletion log rows of the bound org with ``deletedAt >= since_ms``, at most ``limit``, in ``(deletedAt, rowId)``
        order (``app/services/graph_db/deletion_log.py``): dicts of ``ROW_FIELDS``. Every hard delete of a ``records``,
        ``recordGroups`` or ``apps`` node writes one row in its own statement or transaction (``scope = node``); a connector
        or org purge writes one row of its scope.

        A page ends anywhere, also inside a run of rows sharing one ``deletedAt`` (one statement that deletes many nodes).
        To read on, pass the last row's ``deletedAt`` as ``since_ms`` and its ``rowId`` as ``after_row``: the next page
        starts at the row after it. ``rowId`` is opaque, unique within the org, and compared only by the store.

        Raises:
            ValueError: on an ``after_row`` the store cannot read as one of its row ids (PostgreSQL).
            NotImplementedError: from a provider without it.
            Exception: on query failure (never read as "nothing deleted").
        """
        raise NotImplementedError

    async def log_scope_deletion(self, org_id: str, scope: str, connector_id: str | None = None,
                                 transaction: str | None = None) -> None:
        """Write one deletion log row of ``scope`` (``connector`` or ``org``) for a purge that removes a whole connector
        or org, in ``transaction`` when given. ``connector_id`` names the connector of a ``connector`` row.

        Raises:
            ValueError: on a scope other than ``connector`` or ``org``, or a ``connector`` row without its connector.
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    async def trim_deletion_log(self, org_id: str, *, before_ms: int, limit: int) -> int:
        """Remove at most ``limit`` of the bound org's deletion log rows with ``deletedAt < before_ms``, oldest first; the
        number removed (``limit`` removed means more may be left).

        Raises:
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    async def purge_deletion_log(self, org_id: str) -> int:
        """Remove every deletion log row of the bound org, the last step of its erase (``sweep_org_page``,
        ``delete_org_data_page``); the number removed.

        Raises:
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    async def get_records_changed_since(self, org_id: str, connector_id: str, *, since_ms: int,
                                        after: tuple[int, str] | None, limit: int) -> list[dict[str, Any]]:
        """The change feed of the record index: the records of ``connector_id`` in the bound org with ``changedAt >= since_ms``,
        in ``(changedAt, _key)`` order, strictly after ``after`` (the last row's ``(changedAt, _key)``) when given; at most
        ``limit`` rows ``{"_key", "attrRev", "changedAt"}``. A record with no ``changedAt`` is not in the feed
        (:meth:`get_connector_record_keys` reads it). A page may end inside a run of records sharing one ``changedAt``; the
        next page, after its last row, starts at the record after it. Served by an index on
        ``(orgId, connectorId, changedAt, _key)`` on each store.

        Raises:
            ValueError: on a ``limit`` outside ``1..attr_rev.FEED_PAGE_MAX``.
            NotImplementedError: from a provider without it.
            Exception: on query failure (never read as "nothing changed").
        """
        raise NotImplementedError

    async def get_connector_record_keys(self, org_id: str, connector_id: str, *, after_key: str | None,
                                        limit: int) -> list[dict[str, Any]]:
        """Every record of ``connector_id`` in the bound org, in ``_key`` order after ``after_key``: the rows of
        :meth:`get_records_changed_since`, where ``attrRev`` and ``changedAt`` are ``None`` on a record written before the store
        set them. The record index's full pass.

        Raises:
            ValueError: on a ``limit`` outside ``1..attr_rev.FEED_PAGE_MAX``.
            NotImplementedError: from a provider without it.
            Exception: on query failure (never read as "no records").
        """
        raise NotImplementedError

    async def write_resolved_values(self, org_id: str, rows: Sequence[attr_rev.ResolvedValuesRow]) -> list[str]:
        """Write each row's resolved values (``attr_rev.RESOLVED_VALUE_PROPERTIES``) for its record in the bound org, where
        the record belongs to the row's connector, its ``attrRev`` is still ``row.attr_rev`` (absent counts as 0), the stored
        ``rvFence`` is absent or at most ``row.fence``, and the stored ``rvHash`` differs from ``row.rv_hash`` or the stored
        ``rvFence`` carries another ``attrRev`` (``attr_rev.rewrites``); checked in the statement that writes. Returns the keys written; a refused, skipped or missing record is left out. Values never
        outlive their record: a delete that commits while they are written either removes them or makes the write fail.

        Never moves ``attrRev`` or ``changedAt``: the values are an output of the record index, and a bump would hand the
        record back to the feed. Each store keeps them where its bump does not reach (``attr_rev.RESOLVED_VALUES_COLUMN``,
        ``attr_rev.RECORD_VALUES``, the record node's fixed properties).

        Raises:
            ValueError: on more than ``attr_rev.FEED_PAGE_MAX`` rows, or two rows of one record.
            NotImplementedError: from a provider without it.
            Exception: on query failure, a write-write conflict included (nothing is written; the caller writes the page again).
        """
        raise NotImplementedError

    async def read_resolved_values(self, org_id: str, keys: Sequence[str]) -> dict[str, dict[str, Any]]:
        """``{key: {name: value}}`` over ``attr_rev.RESOLVED_VALUE_PROPERTIES`` for the records of ``keys`` in the bound org
        that hold resolved values written at their current ``attrRev`` (``attr_rev.current_values``). A record without them,
        or whose values are of an earlier revision (a claim write since; the next projection replaces them), is absent.

        Raises:
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    async def collect_connector_entities(self, connector_id: str, transaction: str | None = None) -> dict[str, Any]:
        """The keys of a connector's records, record groups, roles and groups: ``record_keys``, ``record_group_keys``,
        ``role_keys``, ``group_keys`` (and the node ids of all of them in ``all_node_ids``). All of them at once, in this
        process's memory: code that can work a page at a time reads pages.

        Raises:
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    async def list_node_collections(self) -> list[str]:
        """The vertex collections that can hold nodes of the bound org: on ArangoDB and Neo4j the schema's node collections
        (``CollectionNames`` and the registered extras) that exist in the store, on PostgreSQL the collections present
        in the org's partition. A store's own index nodes (Neo4j alias nodes) are not collections: they go with their node.

        Raises:
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    async def delete_edges_of_nodes(
        self,
        node_ids: list[str],
        edge_collections: list[str],
        *,
        transaction: str | None = None,
    ) -> tuple[int, list[str]]:
        """Delete every edge of ``edge_collections`` that starts or ends at one of ``node_ids`` (``"collection/key"``);
        the nodes stay. Returns ``(edges removed, edge collections that failed)``; a failed collection is reported, not
        raised.

        Raises:
            NotImplementedError: from a provider without it.
        """
        raise NotImplementedError

    async def delete_access_edges_of_missing_records(self, record_ids: list[str], *, transaction: str | None = None) -> int:
        """For records about to be created, in the transaction that creates them: remove the ``permission``,
        ``inheritPermissions`` and ``belongsTo`` edges at either end of those of ``record_ids`` that have no record stored. Their
        access edges are then the ones their source gives them now. A record that is stored keeps every edge. A child that
        inherited from a missing one inherits again once it is written again, as after any delete.

        An edge another writer has written meanwhile stays, or the call fails as a write conflict. One exception, on PostgreSQL: an edge
        first inserted between this call's lock and its delete can go without a conflict, and its reader can be missing until the next
        full sync; nobody gains access. On ArangoDB the record is looked for
        in the transaction's snapshot: one stored since then makes the caller's own write of that record conflict, which undoes this
        too. That is why it belongs in the creating transaction. Returns how many went; a store whose edges cannot
        outlive their nodes (Neo4j) has none.

        Raises:
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    async def delete_dangling_edges(
        self,
        *,
        after: list[str] | None,
        limit: int,
        older_than_ms: int,
        dry_run: bool,
    ) -> dict[str, Any]:
        """One page of up to ``limit`` edges of one edge collection, in a fixed order after ``after`` (a ``next`` this
        method returned; None: from the start). Those with an end whose node is gone, and last written
        (``updatedAtTimestamp``, else ``createdAtTimestamp``) at or before ``older_than_ms`` or never stamped, are
        deleted; the check is made in the statement that deletes. ``dry_run`` deletes nothing.

        Returns ``{"examined", "deleted" (``"edgeCollection:from->to"``; would-delete in dry-run), "next" (None after
        the last page), "store_wide"}``. ``store_wide`` is True where one store holds every org's edges (ArangoDB): its
        pages cover all orgs, whichever is bound. Where each org's edges are apart (PostgreSQL) the pages are the bound
        org's. A store whose edges cannot outlive their nodes (Neo4j) answers one empty, store-wide page.

        Raises:
            NotImplementedError: from a provider without it.
            Exception: on query failure.
        """
        raise NotImplementedError

    async def delete_unlinked_taxonomy_nodes(self, org_id: str, targets: dict[str, list[str]]) -> int:
        """Delete those taxonomy nodes of ``org_id`` (``{collection: keys}``) that no record links any more, with every
        edge around them (hierarchy edges included) and whatever the store keeps of their aliases; a merge loser and the
        node a loser points at stay. The link is checked in the statement that deletes. Returns how many went.

        Not abstract: the rule lives in ``common/orphan_nodes.py`` (``delete_unlinked_taxonomy``) on ``delete_nodes_if``.
        """
        from app.services.graph_db.common.orphan_nodes import delete_unlinked_taxonomy

        return await delete_unlinked_taxonomy(self, org_id, targets)

    async def set_record_properties(
        self,
        key: str,
        *,
        values: dict[str, Any],
        previous_names: Collection[str],
        controls: dict[str, Any],
        conditions: Sequence[Cond],
        transaction: str | None = None,
    ) -> bool:
        """Replace (not merge) the projected property values of a record, and set
        ``controls`` beside them, only while ``conditions`` hold, in one statement.

        ``values`` maps property name to its stored value. The values the record
        held before and that are not in ``values`` (``previous_names``) are
        removed, so a property the record lost does not linger.

        Returns:
            True iff the write applied.
        """
        raise NotImplementedError

    async def get_records_updated_since(
        self,
        connector_id: str,
        org_id: str,
        *,
        since: int | float,
        after_id: str,
        props_hash: str,
        props_gen: int,
        limit: int,
        transaction: str | None = None,
    ) -> list[dict]:
        """Live records of the connector whose platform write time is at or after ``since`` and whose
        projected property values are out of date for ``(props_hash, props_gen)``, as record documents.

        Ordered by ``(updatedAtTimestamp, id)``; a record sorts after the cursor ``(since, after_id)``
        when its time is later, or equal and its id is greater. Raises when the read fails (an empty
        list means there is nothing, never that the read failed). Implemented for ArangoDB, Neo4j and PostgreSQL.
        """
        raise NotImplementedError

    async def get_records_needing_projection(
        self,
        connector_id: str,
        org_id: str,
        *,
        after_key: str | None,
        props_hash: str,
        props_gen: int,
        limit: int,
        transaction: str | None = None,
    ) -> list[dict]:
        """Live records of the connector, by id after ``after_key``, whose projected property values are
        out of date for ``(props_hash, props_gen)``, as record documents. Raises when the read fails."""
        raise NotImplementedError

    async def ensure_record_change_index(self) -> None:
        """Create the ``(connectorId, updatedAtTimestamp)`` index on records if no equivalent exists, without
        blocking writes where the engine can build in the background. An equivalent index under another
        name is not an error."""
        raise NotImplementedError

    async def record_change_index_online(self) -> bool:
        """Whether that index exists and is built. False while it is absent, populating or failed."""
        raise NotImplementedError

    @abstractmethod
    async def create_node_if_absent(
        self,
        key: str,
        collection: str,
        node: dict[str, Any],
        transaction: str | None = None,
    ) -> bool:
        """Create the node under ``key`` only when no node holds that key, in one
        statement, and leave an existing node untouched.

        Returns:
            True iff this call created the node; False when one already existed
            (including one a racing writer created first).

        Raises:
            Exception: on query failure.
        """
        pass

    @abstractmethod
    async def get_entity_index_candidate(
        self,
        collection: str,
        marker: str,
        *,
        sweep_before: int | None = None,
        transaction: str | None = None,
        state_field: str = "entityIndexState",
    ) -> dict | None:
        """One app or org whose entity index projection is not at ``marker``.

        ``collection`` is ``apps`` or ``organizations``; apps being deleted
        are skipped. With ``sweep_before`` (epoch ms), an org whose stale-point
        sweep last finished before it, or never, is also returned. See
        ``app.modules.indexing.entity_index_rebuild``. ``state_field`` names
        the marker field: ``entityIndexState``, or ``entityFacetsState`` (apps
        only) for the facet backfill.

        Raises:
            ValueError: for any other collection.
            Exception: on query failure.
        """
        pass

    @abstractmethod
    async def page_entity_index_source(
        self,
        source: str,
        scope_id: str,
        after_key: str | None,
        limit: int,
        transaction: str | None = None,
    ) -> list[dict]:
        """One keyset page of ``source`` within ``scope_id``, ordered by key.

        ``source`` is a key of ``ENTITY_INDEX_SOURCES``
        (``app.services.graph_db.entity_index_queries``): records and record
        groups are scoped by connector, taxonomy nodes and departments by org
        (canonical nodes only; departments include global ones). Rows are
        ``{"_key", "name", ...}`` plus the source's extra fields, unfiltered,
        so a page shorter than ``limit`` means the source is exhausted. An
        empty ``scope_id`` returns ``[]`` without querying.

        Raises:
            ValueError: for an unknown source.
            Exception: on query failure.
        """
        pass

    @abstractmethod
    async def page_records_for_vector_membership_backfill(
        self,
        connector_id: str,
        after_key: str | None,
        limit: int,
        transaction: str | None = None,
    ) -> list[dict]:
        """Page records for a connector by stable key for membership backfill.

        Returns ``PAGE_RECORD_FIELDS`` only, ordered by key, with keys
        strictly greater than ``after_key`` when it is set. Soft-deleted
        records are included.
        """
        pass

    @abstractmethod
    async def page_records_for_version_time(
        self,
        connector_id: str,
        after_key: str | None,
        limit: int,
        transaction: str | None = None,
    ) -> list[dict]:
        """A connector's records after ``after_key`` in key order, as ``VERSION_TIME_PAGE_FIELDS``
        (``app.services.graph_db.version_time_queries``); soft-deleted records included. Raises on a failure: an empty page
        reads as "scanned to the end"."""

    @abstractmethod
    async def get_version_time_pending_page(
        self,
        connector_id: str,
        limit: int,
        before: tuple[int, str] | None = None,
        transaction: str | None = None,
    ) -> list[dict]:
        """The connector's records that owe a version-time read (``sourceVersionPendingAt`` set), as whole record
        documents with ``_key``, by ``(sourceVersionPendingAt, key)`` descending and strictly below ``before``. Read from
        the index only those records are in; soft-deleted ones included. At most ``PENDING_PAGE_MAX``. Raises on a failure;
        ``GraphIndexNotReady`` while the index is missing or still building, and a missing one is asked for again (at most
        every few minutes), so a build that failed at schema setup does not skip every run until the next start."""

    @abstractmethod
    async def count_version_time_pending(self, connector_id: str, transaction: str | None = None) -> int:
        """How many of the connector's records owe a version-time read, from the same index. Raises on a failure."""

    @abstractmethod
    async def reindex_single_record(
        self,
        record_id: str,
        user_id: str,
        org_id: str,
        request: Optional["Request"] = None,
        depth: int = 0,
        status_filters: list[str] | None = None,
    ) -> dict:
        """
        Validate and prepare reindex for a single record (permission checks, reset status).
        Does NOT publish events; caller should publish after success.

        Args:
            record_id: Record ID to reindex
            user_id: External user ID
            org_id: Organization ID
            request: Optional request (for signature compatibility)
            depth: Depth for children (0 = only this record)
            status_filters: Optional indexingStatus values; included in sync-events payload
                        for the consumer to filter matched records (parent/children queries).

        Returns:
            Dict: success, recordId, recordName, connector, userRole; or error code/reason
        """
        pass

    @abstractmethod
    async def reindex_record_group_records(
        self,
        record_group_id: str,
        depth: int,
        user_id: str,
        org_id: str,
    ) -> dict:
        """
        Validate record group and user permissions for reindexing.
        Does NOT publish events; caller should publish.

        Args:
            record_group_id: Record group ID
            depth: Depth for traversing children
            user_id: External user ID
            org_id: Organization ID

        Returns:
            Dict: success, connectorId, connectorName, depth, recordGroupId; or error code/reason
        """
        pass

    @abstractmethod
    async def update_indexing_status_for_record_ids(
        self, record_ids: list[str], status: str, *, fields: dict[str, Any] | None = None
    ) -> None:
        """
        Set indexingStatus to the specified status for each id (deduplicated).
        Skips records with isInternal true. Non-string ids are ignored. Pass a one-element list
        for a single record. Generic method for updating record status during reindex operations.
        Skips missing records; logs errors without raising.
        
        Args:
            record_ids: List of record IDs to update
            status: Target status (e.g., ProgressStatus.NOT_STARTED.value, ProgressStatus.QUEUED.value)
            fields: Further fields set in the same statement (a Force reindex's refresh intent); a null value
                clears the field. With ``fields`` a failed statement **raises** (a lost write must not be read as a
                request that was made); without it errors are logged and swallowed
        """
        pass

    async def update_record_fields_for_ids(self, record_ids: list[str], fields: dict[str, Any]) -> int:
        """Set ``fields`` on each existing record that is neither internal nor a placeholder, **whatever its status**,
        and write nothing else. Returns how many records were written; a failure raises (the caller must not read a
        lost write as a request that was made). Implemented for ArangoDB, Neo4j and PostgreSQL."""
        raise NotImplementedError

    async def get_records_with_refresh_intent(
        self, org_id: str, *, after_key: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Live records of the org that carry a ``refreshIntentId``, whatever their status, in key order after
        ``after_key``. Served by an index that holds only such records. A failure raises."""
        raise NotImplementedError

    @abstractmethod
    async def reset_indexing_status_for_connector(
        self,
        connector_id: str,
        status: str,
        exclude_statuses: list[str] | None = None,
        transaction: str | None = None,
        *,
        only_statuses: list[str] | None = None,
        reason: str | None = None,
        visibility: RecordVisibility = RecordVisibility.ALL,
    ) -> None:
        """Set indexingStatus for every record on a connector in one query.

        ``exclude_statuses`` records are left unchanged (typically IN_PROGRESS).
        ``only_statuses``, when given, limits the write to records holding one
        of them. ``reason``, when given, is written alongside the status.
        ``visibility`` defaults to ``ALL`` (trashed records included, which is
        what the vector-store rebuild has always done); ``LIVE`` leaves the
        trash alone.
        """
        pass

    @abstractmethod
    async def claim_push_record(
        self,
        *,
        kb_id: str,
        org_id: str,
        key: str,
        expected: PushExpect | None,
        new: PushSet,
        transaction: str | None = None,
    ) -> PushClaim:
        """Claim a push of record ``key`` in knowledge base ``kb_id``, first in its transaction.

        ``expected=None`` is a create: it succeeds only while no record has the key. Otherwise it
        is an update: it succeeds only while the record is live, in this KB and org, and still
        holds ``expected`` (document id, revision, version), and it then writes ``new`` (document
        id and version; the revision follows with the record upsert). A create takes the KB node's
        lock on Neo4j so two creates of one key serialise; on ArangoDB the record upsert's write
        conflict is the arbiter.

        A KB that is missing or being deleted refuses the claim. The caller rolls its transaction
        back on any result but ``CLAIMED``; a provider error (a write conflict) is raised.
        """
        pass

    @abstractmethod
    async def retag_push_record(
        self,
        *,
        key: str,
        kb_id: str,
        org_id: str,
        expected_revision: str,
        new_revision: str,
        transaction: str | None = None,
    ) -> bool:
        """Set only ``externalRevisionId`` on a live pushed record, while it still holds ``expected_revision``.

        Used when the normaliser tag of a stored revision is upgraded: no content, status or
        event changes. Returns whether the write applied.
        """
        pass

    @abstractmethod
    async def compare_and_set_indexing_status(
        self,
        record_ids: list[str],
        expected: str,
        new_status: str,
        transaction: str | None = None,
    ) -> list[str]:
        """
        Atomically set indexingStatus to `new_status` on each id, but only while that
        id still holds `expected`. One round-trip regardless of how many ids.

        Publishing to the message broker and updating the record are two writes to
        two systems, so they cannot be made atomic. The indexing service may consume
        the event and advance the record (IN_PROGRESS, COMPLETED) before the producer
        gets to mark it QUEUED. An unconditional write would clobber that and strand
        the record at QUEUED forever, so the write has to be conditional rather than
        merely ordered.

        A swap into QUEUED also stamps queuedAtTimestamp, the platform-owned clock
        the stranded-record sweep ages rows on.

        Args:
            record_ids: Record keys to attempt the swap on. Pass a one-element list
                        for a single record.
            expected: Status a record must currently hold for its write to apply
            new_status: Status to write
            transaction: Optional transaction context

        Returns:
            list[str]: The ids actually updated. Ids absent from the result held some
                       other status and were left alone - a normal outcome, not an error.

        Raises:
            Exception: whatever the database raised. A failed write is never answered
                       as an empty list, which means "no id held `expected`".
        """
        pass

    @abstractmethod
    async def list_unsupported_page(
        self,
        org_id: str,
        connector_id: str,
        after_key: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """One page of a connector's live records at FILE_TYPE_NOT_SUPPORTED, in key order after ``after_key``.

        Each row carries ``_key`` plus the fields in ``UNSUPPORTED_PAGE_FIELDS``. A page is a range read
        of an index on (connector, status, key); a page shorter than ``limit`` is the last. A failure
        raises: an empty page reads as "nothing left".
        """
        pass

    async def get_extraction_waiting_page(
        self,
        org_id: str,
        kind: str,
        after_key: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """One page, in key order after ``after_key``, of the INDEXED (``indexingStatus`` COMPLETED) records of ``org_id`` whose
        classification has not run: ``kind`` ``"queued"`` is ``extractionStatus = QUEUED``; ``"deferred"`` is ``extractionStatus =
        NOT_STARTED`` with ``extractionDeferred = true`` (classification waits for first use). Anything else raises ``ValueError``.

        Each row is the whole record document with ``_key``. The three stores answer with a seek of an index on (org, indexing status,
        extraction state, key) read in its own order, so a page costs a page however many other records the organisation holds (the
        fallback below, for a store or a test double with no such index, filters ``get_documents_paginated`` and costs what it costs).
        A page shorter than ``limit`` is the last. A failure raises ``GraphQueryError``.
        """
        if kind not in EXTRACTION_WAITING_KINDS:
            raise ValueError(f"get_extraction_waiting_page pages {EXTRACTION_WAITING_KINDS}, not {kind!r}")
        filters: dict[str, Any] = {"indexingStatus": "COMPLETED", "orgId": org_id}
        if kind == "queued":
            filters["extractionStatus"] = "QUEUED"
        else:
            filters.update({"extractionStatus": "NOT_STARTED", "extractionDeferred": True})
        return await self.get_documents_paginated(
            CollectionNames.RECORDS.value, limit=limit, filters=filters, sort_field="_key", raise_on_error=True, after_key=after_key or "",
        )

    @abstractmethod
    async def mark_waiting_records(self, org_id: str, rows: list[tuple[str, float]], deferring: Sequence[str] = ()) -> int:
        """Give records that are waiting (QUEUED or NOT_STARTED) the marker the due seek reads, and a numeric queue time where they have none: ``rows`` are
        ``(key, queue time)``, the time to use for a record whose own is not a number. Only records of ``org_id`` still in a waiting status are written, in one
        statement per call, so a record a consumer took meanwhile is left alone; ``deferring`` names keys that also get ``deferralPending`` (a rate-limit wait pending that the record was written without); a record that already has both is rewritten to the same values. Returns how many
        records were written. PostgreSQL has no marker (its partial index is defined by the status): it normalises the queue time alone. A failure raises."""
        raise NotImplementedError

    @abstractmethod
    async def get_waiting_split_page(
        self,
        org_id: str,
        kind: str,
        status: str,
        connector_id: str | None,
        bound: float,
        after: tuple[float, str] | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """One page of one kind of waiting record of ``org_id`` in ``status`` (QUEUED or NOT_STARTED), read from the index that holds only that kind.

        ``kind`` is ``"due"`` (a connector's records that carry the waiting marker, with a queue time at or before ``bound``, in (queue time, id) order),
        ``"deferral"`` (the records of the org whose rate-limit wait is pending and ends at or before ``bound``, in (end of the wait, id) order) or
        ``"upload"`` (a connector's uploads the sweep may re-send, in id order; ``bound`` is not used). ``connector_id`` is required for ``due`` and
        ``upload`` and not used for ``deferral``. ``after`` is ``(clock, id)`` of the last row of the page before (``WaitingRecordPage.last_clock`` and
        ``last_key``), None for the first page. A record that has no marker, or whose queue time is not a number, is in none of them: the sweep's walk of
        the waiting set finds those until the marker is backfilled. A failure raises; an index that is not usable raises ``GraphIndexNotReady``."""
        raise NotImplementedError

    @abstractmethod
    async def get_waiting_record_page(
        self,
        org_id: str,
        connector_id: str,
        status: str,
        after_key: str | None,
        limit: int,
        *,
        count_foreign: bool = True,
    ) -> list[dict[str, Any]]:
        """One page of a connector's records of ``org_id`` that wait for indexing (``status`` is QUEUED or NOT_STARTED, anything else
        raises ``ValueError``), in key order after ``after_key``, at most ``limit``.

        Each row is the whole record document, as ``get_documents_paginated`` returns it, with ``_key``. The cost of a page is the cost
        of ``limit`` rows wherever the page is and however many other records the store holds: the read is a seek of an index on
        (connector, status, key) and its order is the index's, so no store sorts the waiting set. The result carries ``rows_read`` and ``last_key``: where
        the store reads other orgs' rows (Neo4j) a page can hold fewer than ``limit`` of this org's records, or none, and more can follow, so the
        walk ends when ``rows_read`` is below ``limit`` and otherwise continues from ``last_key``. ``count_foreign=False`` keeps other orgs' rows out of the read where the store would otherwise read them (Neo4j): a walk of a connector that belongs to
        no org passes it, since every org's rows on such a connector are legitimately another org's. On Neo4j that read filters the org after the seek, so a page of a connector that holds many rows of other orgs ahead of this one's costs those rows: the cost bound of the page holds for a connector of one org, which is every connector but a legacy one that belongs to none. A record that leaves the status while a walk runs shifts nothing: the next page starts after the last key, not at an
        offset. A failure raises ``GraphQueryError`` (an empty page reads as "nothing left", and the sweeps act on that).
        """
        pass

    @abstractmethod
    async def get_virtual_record_mappings_page(
        self,
        org_id: str | None,
        after_key: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """One page of ``virtualRecordToDocIdMapping`` documents in key order after ``after_key`` (``None`` or "" for the first), at most ``limit``:
        those of ``org_id``, or, with ``org_id`` None, of every org and of none (the unscoped walk; a store that keeps every row under an org
        refuses it with ``SystemContextNotAllowed``, as ``get_documents_paginated`` does).

        Each row is the whole document with ``_key``. The read is a seek of an index on (org, key) (or the key's own), in its order, so a page costs
        a page however many mappings there are; a page shorter than ``limit`` is the last. A failure raises ``GraphQueryError``.
        """
        pass

    @abstractmethod
    async def transition_unsupported(self, record_ids: list[str], to_status: str) -> list[str]:
        """Move each record still at FILE_TYPE_NOT_SUPPORTED to ``to_status`` and clear its reason, in one statement.

        A move into QUEUED also stamps ``queuedAtTimestamp``, as ``compare_and_set_indexing_status`` does.
        Returns the ids moved; a record that left FILE_TYPE_NOT_SUPPORTED meanwhile is left alone. A
        failure raises.
        """
        pass

    # ==================== Pipeline stage states ====================

    @abstractmethod
    async def stage_state_get(self, key: str) -> dict[str, Any] | None:
        """One stage-state document by key (``id`` holds the key), or None."""

    @abstractmethod
    async def stage_states_for_revision(self, virtual_record_id: str, rev: str) -> list[dict[str, Any]]:
        """Every stage-state document of one content revision."""

    @abstractmethod
    async def stage_state_org_for_virtual_record(self, virtual_record_id: str) -> str | None:
        """The ``orgId`` named by any stage state of this virtual record, or None."""

    @abstractmethod
    async def stage_state_create(self, document: dict[str, Any]) -> bool:
        """Insert a stage state on its unique key (``document["id"]``); False when the key exists.

        Raises on infrastructure errors, so an outage is never mistaken for a lost race.
        """

    @abstractmethod
    async def stage_state_compare_and_set(
        self,
        key: str,
        expected: str,
        new: str,
        fields: dict[str, Any],
        *,
        expected_attempt: int | None = None,
    ) -> bool:
        """Set ``status`` to ``new`` and write ``fields`` in one statement, only while ``status == expected``
        (and, with ``expected_attempt``, while ``attempt`` is still that run's).

        False when the status was something else or a concurrent writer won; raises on infrastructure errors.
        """

    @abstractmethod
    async def stage_states_stale(
        self, statuses: list[str], updated_before_ms: int, limit: int
    ) -> list[dict[str, Any]]:
        """Stage states in ``statuses`` with ``updatedAtMs < updated_before_ms``, oldest first."""

    @abstractmethod
    async def stage_states_delete_for_virtual_records(self, virtual_record_ids: list[str]) -> int:
        """Delete the stage states of every revision of these virtual records; returns how many went.

        Raises on infrastructure errors.
        """

    @abstractmethod
    async def get_stage_states_with_records(
        self,
        org_id: str,
        connector_id: str,
        stage: str,
        status: str,
        *,
        limit: int,
        after_key: str | None = None,
        exclude_indexing_statuses: list[str] | None = None,
    ) -> list[tuple[str, list[str]]]:
        """A page of the connector's ``stage`` states in ``status``: up to ``limit`` of them,
        by state key after ``after_key``, each with the keys of the connector's live,
        non-placeholder records on that state's revision whose ``indexingStatus`` is not in
        ``exclude_indexing_statuses``. A state none of whose records qualifies has an empty
        list and still advances the page.

        For stages with no status field on the record. Raises on infrastructure errors.
        """

    @abstractmethod
    async def get_switch_pointers(self, after_key: str | None, limit: int) -> list[dict[str, Any]]:
        """A page of ``virtualRecordToDocIdMapping`` rows by key, with what the retirement sweep and the
        stray pass need of the stored-write protocol: ``{"virtualRecordId", "orgId", "documentId",
        "switchSeq", "lastSwitchAt", "retired"}``, ``retired`` always a list (decoded on Neo4j, where
        it is stored as a JSON string). Raises on infrastructure errors."""

    @abstractmethod
    async def stage_states_unheld_revisions(
        self, virtual_record_ids: list[str], *, updated_before_ms: int
    ) -> list[tuple[str, str]]:
        """``(virtualRecordId, rev)`` of these virtual records' revisions that have stage states,
        that no record holding the virtual record is on (``contentRev``; records in the trash
        count), and whose newest state was updated before ``updated_before_ms``.

        Sorted by virtual record id, then rev. Raises on infrastructure errors.
        """

    @abstractmethod
    async def stage_states_delete_unheld_revisions(
        self, revisions: list[tuple[str, str]], *, updated_before_ms: int
    ) -> int:
        """Delete the stage states of each ``(virtualRecordId, rev)`` that still meets the rule of
        :meth:`stage_states_unheld_revisions`, re-checked in the delete itself; returns how many went.

        Raises on infrastructure errors.
        """

    @abstractmethod
    async def get_revision_pointers(self, after_key: str | None, limit: int) -> list[dict[str, Any]]:
        """A page of ``virtualRecordToDocIdMapping`` rows, up to ``limit`` by key after ``after_key``.

        Each is ``{"virtualRecordId", "orgId", "currentRev", "previousRev"}``; the revs are None
        on a row whose virtual record has no artifact set, and such rows are returned too, so
        one walk covers every virtual record. Raises on infrastructure errors.
        """

    @abstractmethod
    async def get_record_content_revs(
        self,
        record_ids: list[str],
        *,
        status_field: str,
        statuses: list[str],
        exclude_indexing_statuses: list[str] | None = None,
    ) -> dict[str, str | None]:
        """Record id -> its ``contentRev`` (None when it has none), for the given live records whose
        ``status_field`` is still in ``statuses`` and whose ``indexingStatus`` is not in
        ``exclude_indexing_statuses``.

        Re-checks a selection and reads the revision in one statement, so a revision returned
        is one the record holds while still selected. Raises on infrastructure errors.
        """

    @abstractmethod
    async def compare_and_set_record_fields(
        self,
        record_ids: list[str],
        content_rev: str,
        fields: dict[str, Any],
        *,
        if_searchable: dict[str, Any] | None = None,
    ) -> list[str]:
        """Write ``fields`` on each record whose ``contentRev`` equals ``content_rev``, in one statement.

        ``if_searchable`` is written in the same statement, but only on a record whose
        ``indexingStatus`` is COMPLETED: an enrichment outcome's ``reason`` must not replace
        the reason a record could not be indexed.
        Returns the ids updated; a record that moved to another revision is left alone.
        Raises on infrastructure errors.
        """

    # ==================== Duplicate copies that owe enrichment ====================

    @abstractmethod
    async def owed_copies_for_revision(
        self, org_id: str, virtual_record_id: str, rev: str, stage: str, after_key: str, limit: int
    ) -> list[dict[str, Any]]:
        """Records of the org on ``(virtual_record_id, rev)`` carrying the ``stage`` owed marker,
        with key > ``after_key``, ordered by key, at most ``limit``. Whatever their due time.
        Rides the ``virtualRecordId`` index. Raises on infrastructure errors."""

    @abstractmethod
    async def owed_copies_due(
        self, org_id: str, stage: str, due_at_or_before_ms: int, after: tuple[int, str] | None, limit: int
    ) -> list[dict[str, Any]]:
        """Records carrying the ``stage`` due time ``<= due_at_or_before_ms``, keyset-ordered by
        ``(dueAt, key)`` after ``after``, at most ``limit``. Uses the owed-row index; rows with no due time
        are not read. Raises on infrastructure errors."""

    @abstractmethod
    async def settle_owed_copy(
        self,
        record_id: str,
        rev: str,
        stage: str,
        fields: dict[str, Any],
        *,
        keep_marker: bool = False,
        expected_due_ms: int | None = None,
        fence_due: bool = False,
    ) -> bool:
        """The fenced settle CAS: only while the record is COMPLETED, on ``contentRev == rev`` and the
        ``stage`` marker is present, write ``fields`` and REMOVE the marker and its due time
        (with ``keep_marker``, remove only the due time). False when the fence fails (a no-op).
        With ``fence_due`` the whole CAS also requires the stored due time to equal ``expected_due_ms``, where
        None means "must be absent": a settle that read the copy earlier (with or without a due time) must not
        erase a due time a follower wrote since (a follower that wrote a due time since is not overwritten). Without ``fence_due`` the due time is
        not compared (``expected_due_ms`` is then ignored).
        Removing the marker (a real settle) is final and needs no due-time fence.
        Raises on infrastructure errors."""

    @abstractmethod
    async def set_owed_due_time(
        self,
        record_id: str,
        rev: str,
        stage: str,
        due_at_ms: int | None,
        *,
        expected_due_ms: int | None = None,
        fence_due: bool = False,
    ) -> bool:
        """Set (or, with None, remove) the ``stage`` due time, only while the marker is present and
        ``contentRev == rev`` and, with ``fence_due``, the stored due time still equals ``expected_due_ms``
        (None = must be absent). Every removal passes ``fence_due=True`` with the value it read. False when the fence fails. Raises on infrastructure errors."""

    @abstractmethod
    async def remove_orphan_owed_markers(self, record_id: str, rev: str) -> bool:
        """Remove both markers and due times when the record is still on ``rev`` and is not COMPLETED. A record that moved to another
        revision is left alone, whatever its status: its markers were written for that revision (a revision change drops the old ones in
        the same write), so a cleanup that observed an older row must not take them. True when removed."""

    @abstractmethod
    async def stage_state_followers_cas(
        self,
        key: str,
        *,
        expected_attempt: int,
        expected_after_key: str | None,
        after_key: str | None,
        clear_due: bool,
    ) -> bool:
        """Follower progress on a terminal stage-state row, fenced on ``attempt`` and on the
        ``followersAfterKey`` the caller read (None = absent). Writes ``followersAfterKey = after_key``
        and, with ``clear_due``, REMOVES ``followersDue`` and ``followersAfterKey``. False when the fence
        fails. Raises on infrastructure errors."""

    @abstractmethod
    async def stage_states_followers_due(self, updated_before_ms: int, limit: int) -> list[dict[str, Any]]:
        """Terminal stage states with ``followersDue`` set and ``updatedAtMs < updated_before_ms``, oldest first."""

    @abstractmethod
    async def get_existing_keys(
        self,
        collection: str,
        keys: list[str],
        transaction: str | None = None,
    ) -> set[str]:
        """The subset of ``keys`` that exist in ``collection``; raises when the read fails.

        A delete is complete when none of the keys it collected remain, so unlike
        ``get_existing_record_keys`` a failed read must not look like "nothing remains".
        """

    @abstractmethod
    async def get_existing_record_keys(
        self,
        record_ids: list[str],
        transaction: str | None = None,
    ) -> set[str]:
        """
        Return the subset of record_ids that exist, in one round-trip.

        Args:
            record_ids: Record keys to check
            transaction: Optional transaction context

        Returns:
            set[str]: Keys that exist. Missing ids are simply absent.
        """
        pass

    @abstractmethod
    async def get_documents_by_status(
        self,
        collection: str,
        status: str,
        transaction: str | None = None
    ) -> list[dict]:
        """
        Get all documents with a specific indexing status.

        Args:
            collection (str): Collection name
            status (str): Status to filter by
            transaction (Optional[str]): Optional transaction context

        Returns:
            List[Dict]: List of matching documents
        """
        pass

    @abstractmethod
    async def get_record_by_conversation_index(
        self,
        connector_id: str,
        conversation_index: str,
        thread_id: str,
        org_id: str,
        user_id: str,
        transaction: str | None = None
    ) -> Optional['Record']:
        """
        Get a record by conversation index (for email/chat connectors).

        Args:
            connector_id (str): Connector ID
            conversation_index (str): Conversation index
            thread_id (str): Thread ID
            org_id (str): Organization ID
            user_id (str): User ID
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: Record data if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_record_by_issue_key(
        self,
        connector_id: str,
        issue_key: str,
        transaction: str | None = None
    ) -> Optional['Record']:
        """
        Get the ticket a Jira or Linear key (e.g., PROJ-123) names, by the key in its weburl.

        Args:
            connector_id: Connector ID
            issue_key: Jira or Linear issue key (e.g., "PROJ-123")
            transaction: Optional transaction ID

        Returns:
            Optional[Record]: Record if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_record_by_weburl(
        self,
        weburl: str,
        org_id: str | None = None,
        transaction: str | None = None
    ) -> Optional['Record']:
        """
        Get record by weburl (exact match).

        Args:
            weburl: Web URL to search for
            org_id: Optional organization ID to filter by
            transaction: Optional transaction ID

        Returns:
            Optional[Record]: Record if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_records_by_weburls(
        self,
        weburls: list[str],
        org_id: str,
        per_address: int = 2,
        transaction: str | None = None,
        *,
        include_deleted: bool = False,
    ) -> list[dict[str, Any]]:
        """The live records of the org stored under any of ``weburls`` (exact
        match), in any connector. Link records and placeholders are left out:
        they hold an address, they do not live at it.

        Used to join a record to the records whose addresses it pastes.

        Args:
            weburls: Exact ``webUrl`` values. Empty returns ``[]`` without querying.
            org_id: Organization scope. Empty returns ``[]`` without querying.
            per_address: Most rows per address, records that are not dependent
                nodes first; each address is looked up on its own.
            transaction: Optional transaction ID.
            include_deleted: Also return deleted records, so a caller asking who may
                read what is at an address can tell a deleted record from no record.

        Returns:
            Rows ``{"id", "recordType", "connectorName", "webUrl",
            "isDependentNode"}``, records that are not dependent nodes first at each address, so
            a ticket is never dropped for its attachments, and one address
            never crowds out another.

        Raises:
            Exception: on a query failure. Callers must not read a failure as
            "nothing lives at this address".
        """
        pass

    @abstractmethod
    async def get_address_links_batch(
        self,
        record_ids: list[str],
        org_id: str,
        limit_per_record: int | None = None,
        transaction: str | None = None,
    ) -> dict[str, dict[str, list[str]]]:
        """For each record, the live records joined to it because one names the
        other by web address or issue key (``recordLinks`` edges carrying
        ``matchedBy``). Links the source system made itself are not included.

        **No permission check**: the caller filters the ids before showing them.

        Args:
            record_ids: Records to read. Empty returns ``{}`` without querying.
            org_id: Organization scope. Empty returns ``{}`` without querying.
            limit_per_record: Most ids per direction per record, smallest ids
                first; None returns every one, so a caller that filters by
                access before it caps sees them all.
            transaction: Optional transaction ID.

        Returns:
            ``{record_id: {"mentioned_in": [...], "links_to": [...]}}`` for
            every record asked about: ``mentioned_in`` holds the records that
            name it, ``links_to`` the records it names.

        Raises:
            Exception: on a query failure, like the other reads behind these
                joins; the chat enrichment catches it and adds nothing.
        """
        pass

    @abstractmethod
    async def get_issue_sites(
        self,
        org_id: str,
        connector_names: list[str],
        limit: int | None = None,
        transaction: str | None = None,
    ) -> list[str]:
        """The Jira sites the org syncs, read from its live tickets' addresses.

        A ticket stored at ``https://acme.atlassian.net/browse/PA-1`` gives
        ``https://acme.atlassian.net``: what comes before ``/browse/``. Used to
        turn an issue key found in text into the addresses the issue may be
        stored under.

        Args:
            org_id: Organization scope. Empty returns ``[]`` without querying.
            connector_names: Only tickets of these connectors are read.
            limit: Most sites returned; None returns every one.
            transaction: Optional transaction ID.

        Returns:
            Distinct site prefixes, sorted.

        Raises:
            Exception: on a query failure, so it is never cached as "no site".
        """
        pass

    @abstractmethod
    async def get_records_linking_to_weburls(
        self,
        weburls: list[str],
        org_id: str,
        connector_names: list[str],
        limit: int = 100,
        after: str | None = None,
        transaction: str | None = None,
    ) -> list[str]:
        """Ids of the live records that hold a link to any of ``weburls``.

        A connector that keeps each pasted address as a ``LINK`` record under
        the record that pasted it (a Slack message) is read here: the link
        record is matched by its ``webUrl`` (exact), then its parent through
        the ``PARENT_CHILD`` relation is returned.

        Args:
            weburls: Exact ``webUrl`` values of the link records. Empty returns
                ``[]`` without querying.
            org_id: Organization scope. Empty returns ``[]`` without querying.
            connector_names: Only link records of these connectors are read.
            limit: Most ids returned: one page.
            after: Return only ids after this one; pass the last id of a page
                to read the next.
            transaction: Optional transaction ID.

        Returns:
            Distinct record ids in ascending order.

        Raises:
            Exception: on a query failure.
        """
        pass

    # ---- Link keys: references and targets that meet at a key node, whatever order they are saved in. ----
    # A holder record stores ``REFERS_TO`` each key its text names; a target record ``LIVES_AT`` each key it can be found
    # at while it can be a target (live, not a placeholder, not a ``LINK`` record), and ``LIVED_AT`` while it is in the
    # trash. A holder's link state object (one per holder, never the record itself) carries the holder's owed work and
    # is the lock its materialise takes; a key node carries the target side's owed work (``token``) and the overflow
    # cursor of a probe of its referrers. Only the address-matched ``LINKED_TO`` edges (``matchedBy`` url or key) are
    # derived from these facts; every reader reads those edges, never a key or a reference.

    @abstractmethod
    async def replace_record_refs(
        self, org_id: str, rows: list[dict], token: str, now_ms: int, transaction: str | None = None,
    ) -> list[str]:
        """Phase 1, holder side, one statement for all ``rows``.

        Each row is ``{"id", "part", "refs": [{"key", "relation", "matchedBy"}], "ensureState": bool, "digest"}``.
        Merges the key nodes (ascending key order), replaces the holder's ``REFERS_TO`` edges of that part with
        ``refs``, writes ``digest`` as the record's ``linkRefsDigest`` in the same statement (so the digest and the
        facts it describes commit together, with or without a real transaction), creates the holder's link state
        object when it has a reference or ``ensureState`` is set, and sets its ``work`` to ``token`` and ``workAt`` to
        ``now_ms``. Reads no other record's link facts.

        Whether a row is written is decided by the record's stored ``linkRefsDigest``, read under the record's write
        lock in this statement (on ArangoDB, in the transaction's snapshot, which a later commit turns into a write
        conflict). A row whose ``digest`` is stored already is skipped whole: no record field, edge or ``work`` is
        written, so an unchanged record costs no write, and a save that read the record before another save of it
        committed still writes its own references. A row with ``"expect": {"digest": d}`` (a writer that planned from
        rows read before its transaction, such as the backfill) is written only while the stored digest is still
        ``d`` (None: unset); otherwise it is skipped whole, and a newer save's facts stay.

        Returns the holder ids whose work was set. Raises on a failure."""

    @abstractmethod
    async def attach_link_keys(
        self, org_id: str, rows: list[dict], token: str, now_ms: int, transaction: str | None = None,
    ) -> dict[str, list[str]]:
        """Phase 1, target side, one statement for all ``rows``.

        Each row is ``{"id", "keys": [{"key", "origin"}], "dependent": bool, "origin": str | None, "digest"}``.
        Re-points the record's ``LIVES_AT``/``LIVED_AT`` edges to exactly ``keys`` and writes ``digest`` as its
        ``linkKeysDigest`` in the same statement. The kind of an edge it writes is decided in the
        statement from the stored record: ``LIVES_AT`` while it is live, ``LIVED_AT`` while it is in the trash; a
        placeholder or ``LINK`` record gets none. Sets ``token`` on every key whose ``LIVES_AT`` it adds, removes or
        changes (``dependent``, ``origin``), and clears that key's cursor. Writes ``origin`` on the record's link state
        object when it has one, and sets its ``work`` to ``token`` when its keys or origin changed.
        A row whose ``digest`` is the stored ``linkKeysDigest``, compared under the record's lock as for
        ``replace_record_refs``, writes no record field, edge or token; only the link state's origin is still checked
        (a reference write in the same transaction may have just created the state). A row with
        ``"expect": {"digest": d}`` is written only while the record's ``linkKeysDigest`` is still ``d``, as for
        ``replace_record_refs``.

        Returns ``{"keys": [...], "holders": [...]}``: the keys given a token and the holders given work."""

    @abstractmethod
    async def set_link_eligibility(
        self, org_id: str, record_ids: list[str], token: str, now_ms: int, *, live: bool,
        transaction: str | None = None,
    ) -> list[str]:
        """Moves the records' ``LIVES_AT`` edges to ``LIVED_AT`` (``live`` false) or back (``live`` true), keeping
        their properties, and sets ``token`` on each key whose ``LIVES_AT`` changed. A record moved back only when it
        is stored live. The same fragment runs inside every soft delete and restore statement; this method runs it
        alone. Returns the keys given a token."""

    @abstractmethod
    async def materialise_links(
        self, org_id: str, holders: dict[str, str | None], transaction: str | None = None,
    ) -> dict[str, int]:
        """Phase 2 for these holders (id -> the work token it was started for, or None), one unit.

        Takes each holder's link state lock in ascending id order (a write of ``rev``), and only then reads the
        holder's ``REFERS_TO`` keys and, per key, the best target, from bounded reads of its ``LIVES_AT`` rows (address
        key: not dependent first, then id; bare key: the lowest id on the holder's own origin, else the lowest id
        not dependent when those rows are all on one origin, so two sites with the key are ambiguous and two copies
        on one site are not), live, not a placeholder, not ``LINK``, never the holder itself. Upserts the
        missing address-matched ``LINKED_TO`` edges, deletes the address-matched edges no reference gives (never an
        edge without ``matchedBy``), clears ``work`` where it still equals the token given, and removes the state
        object of a holder left with no reference, no address-matched edge and no work. A holder whose state object is
        gone is skipped. Writes no field of a record.

        Returns counts: ``locked``, ``written``, ``removed``, ``cleared``."""

    @abstractmethod
    async def link_referrers(
        self, org_id: str, key: str, after: str | None, limit: int, transaction: str | None = None,
    ) -> list[str]:
        """Ids of the holders that refer to ``key``, ascending, after ``after``: one page."""

    @abstractmethod
    async def link_key_states(self, org_id: str, keys: list[str], transaction: str | None = None) -> dict[str, dict]:
        """``{key: {"token", "cursor"}}`` for the key nodes that exist."""

    @abstractmethod
    async def finish_key_probe(
        self, org_id: str, key: str, token: str | None, cursor: str | None, transaction: str | None = None,
    ) -> bool:
        """End one probe of ``key`` started when its token was ``token``. With ``cursor`` None (the last page was
        read), clears the token, the cursor and the targets' join-pending flag, only while the token is still
        ``token``; otherwise writes ``cursor`` and sets the flag on the key's targets, only while the token is still
        ``token``. Returns whether it wrote."""

    @abstractmethod
    async def owed_link_holders(self, before_ms: int, limit: int) -> list[OwedLinkHolder]:
        """Across orgs, the oldest holders with work set before ``before_ms``, by ``workAt`` then id. For the
        reconciler, which repairs each inside its org."""

    @abstractmethod
    async def owed_link_keys(self, before_ms: int, limit: int) -> list[OwedLinkKey]:
        """Across orgs, the oldest keys with a token set before ``before_ms`` or with a cursor (any age), by
        ``tokenAt`` then key."""

    @abstractmethod
    async def link_backfill_page(self, org_id: str, after: str | None, limit: int) -> list[dict]:
        """One page of the org's records by id, for the link backfill: ``id``, ``webUrl``, ``recordType``,
        ``isDependentNode``, ``isPlaceholder``, ``isDeleted``, ``linkKeysDigest``, ``linkRefsDigest`` and, for a
        ``LINK`` record, ``holderId`` (its parent record), ``holderRefsDigest`` and, while that is unset,
        ``holderUrls``: the addresses of all the holder's ``LINK`` children, by id, up to
        ``LINK_BACKFILL_HOLDER_URLS``, whichever page they fall on. A child counts while it is live, or while the
        holder is trashed and the child carries the holder's ``deleteBatchId`` (restoring that batch brings both back):
        a child trashed on its own is a link someone removed. A trashed holder is still answered, since a soft delete
        keeps a record's references and a restore after the backfill would otherwise leave it with none."""

    @abstractmethod
    async def link_catchup_page(self, org_id: str, connector_id: str, since: int | float, after_id: str,
                                limit: int) -> list[dict]:
        """One page of the connector's records written at or after ``since``, for the link catch-up: the rows of
        ``link_backfill_page`` plus ``updatedAtTimestamp``, ordered by ``(updatedAtTimestamp, id)`` from the cursor
        ``(since, after_id)`` (a record sorts after it when its time is later, or equal and its id is greater; ``""``
        takes every id at ``since``). Every record, keyed or not and live or trashed; a record with no numeric
        ``updatedAtTimestamp`` is not on the record change index and is not answered. Read through that index, never a
        scan of the org. Raises when the read fails."""

    @abstractmethod
    async def get_records_by_parent(
        self,
        connector_id: str,
        parent_external_record_id: str,
        record_type: str | None = None,
        transaction: str | None = None,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list['Record']:
        """
        Get all child records for a parent record by parent_external_record_id.
        Optionally filter by record_type.

        Matched on the child's stored ``externalParentId``, not on hierarchy
        edges: a child whose PARENT_CHILD edge was removed is still returned,
        which the web connector's relink after a full sync relies on.

        Live children only by default, so a folder whose children are all in
        the trash reads as empty.

        Args:
            connector_id (str): Connector ID
            parent_external_record_id (str): Parent record's external ID
            record_type (Optional[str]): Optional filter by record type (e.g., "COMMENT", "FILE", "TICKET")
            transaction (Optional[Any]): Optional transaction context
            visibility: ``LIVE`` (default) leaves out records in the trash,
                ``DELETED`` returns only those, ``ALL`` returns both.

        Returns:
            List[Dict]: List of child records
        """
        pass

    @abstractmethod
    async def get_records_by_record_type(
        self,
        connector_id: str,
        record_type: str,
        transaction: str | None = None,
    ) -> list['Record']:
        """Return this connector's records of ``record_type``.

        Args:
            connector_id: Connector ID
            record_type: Record type value (e.g. ``DATABASE``, ``WEBPAGE``)
            transaction: Optional transaction context
        """
        pass

    @abstractmethod
    async def get_records_by_record_group(
        self,
        record_group_id: str,
        connector_id: str,
        org_id: str,
        depth: int,
        user_key: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        transaction: str | None = None,
        status_filters: list[str] | None = None,
        after_key: str | None = None,
        exclude_statuses: list[str] | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list['Record']:
        """
        Get all records belonging to a record group up to a specified depth.
        Uses belongsTo edges for nested record group traversal and optional
        permission checks via the knowledge hub permission model.

        Includes:
        - Records directly in the group (via belongsTo edges)
        - Records in nested record groups up to depth levels (via belongsTo edges)

        Args:
            record_group_id (str): Record group ID
            connector_id (str): Connector ID filter (records matching this connectorId are returned)
            org_id (str): Organization ID (for security filtering)
            depth (int): Depth for traversing children and nested record groups
                        (-1 = unlimited, 0 = only direct records, 1 = direct + 1 level nested, etc.)
            user_key (Optional[str]): User key for permission filtering. When provided,
                        only records the user has permission to access are returned.
                        Uses the same permission model as knowledge hub (10 permission paths).
            limit (Optional[int]): Maximum number of records to return (for pagination)
            offset (int): Number of records to skip (for pagination)
            transaction (Optional[str]): Optional transaction ID
            status_filters (Optional[List[str]]): When set, only records with
                        indexingStatus in this list are returned.
            after_key (Optional[str]): Keyset cursor - return only records whose key
                        sorts strictly after this value. Prefer this over offset when
                        paginating a result set that mutates while being iterated.
            exclude_statuses (Optional[List[str]]): Status values to exclude, applied
                        on top of status_filters.
            raise_on_error (bool): Raise a failed read instead of answering that there is none.

        Returns:
            List[Record]: List of properly typed Record instances. Origin is not
                        hard-filtered here; both CONNECTOR and UPLOAD records may
                        be returned when they match connectorId/org/permission constraints.
        """
        pass

    async def sample_record_ids_in_group(
        self, record_group_id: str, connector_id: str, org_id: str, record_type: str, limit: int,
    ) -> list[str]:
        """Up to ``limit`` ids of live records of ``record_type`` filed directly in a record group: a sample for an access check, in no
        particular order. It raises on a failed read rather than answering ``[]``, as every override must.

        This default samples the first ``limit`` direct records of any type (``get_records_by_record_group``, raising on a failed
        read so a caller never takes an outage for "no readable record") and keeps the ones of ``record_type``. PostgreSQL
        overrides it with a read that stops at ``limit``.
        """
        records = await self.get_records_by_record_group(
            record_group_id=record_group_id, connector_id=connector_id, org_id=org_id, depth=0, limit=limit,
            raise_on_error=True,
        ) or []
        return [r.id for r in records if getattr(r, "record_type", None) == record_type]

    @abstractmethod
    async def get_records_by_parent_record(
        self,
        parent_record_id: str,
        connector_id: str,
        org_id: str,
        depth: int,
        user_key: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        transaction: str | None = None,
        status_filters: list[str] | None = None,
        after_key: str | None = None,
        exclude_statuses: list[str] | None = None,
    ) -> list['Record']:
        """
        Get all child records of a parent record (folder) up to a specified depth.
        Uses graph traversal on record relations. Parent record is always included.

        Args:
            parent_record_id (str): Record ID of the parent (folder)
            connector_id (str): Connector ID (all records should be from same connector)
            org_id (str): Organization ID (for security filtering)
            depth (int): Depth for traversing children
                        (-1 = unlimited, 0 = only parent, 1 = direct children,
                         2 = children + grandchildren, etc.)
            user_key (Optional[str]): User key for permission filtering. When provided,
                        only records the user has permission to access are returned.
                        Uses the same permission model as knowledge hub (10 permission paths).
            limit (Optional[int]): Maximum number of records to return (for pagination)
            offset (int): Number of records to skip (for pagination)
            transaction (Optional[str]): Optional transaction ID
            status_filters (Optional[List[str]]): When set, only records with
                        indexingStatus in this list are returned.
            after_key (Optional[str]): Keyset cursor - return only records whose key
                        sorts strictly after this value. Prefer this over offset when
                        paginating a result set that mutates while being iterated.
            exclude_statuses (Optional[List[str]]): Status values to exclude, applied
                        on top of status_filters.

        Returns:
            List[Record]: List of properly typed Record instances, sorted by key.
        """
        pass

    # ==================== Record Group Operations ====================

    @abstractmethod
    async def get_record_group_by_external_id(
        self,
        connector_id: str,
        external_id: str,
        transaction: str | None = None
    ) -> Optional['RecordGroup']:
        """
        Get a record group by its external ID.

        Args:
            connector_id (str): Connector ID
            external_id (str): External record group ID
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: Record group data if found, None otherwise. None means
                there is no such group - never that the lookup failed.

        Raises:
            GraphQueryError: The lookup could not be read. Callers create a group
                when they are told None, so a failure must not look like one.
        """
        pass

    @abstractmethod
    async def get_record_group_by_id(
        self,
        record_group_id: str,
        transaction: str | None = None
    ) -> dict | None:
        """
        Get a record group by its internal ID.

        Args:
            record_group_id: Internal record group ID
            transaction: Optional transaction context

        Returns:
            Optional[Dict]: Record group data if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_record_path(
        self,
        record_id: str,
        transaction: str | None = None
    ) -> str | None:
        pass

    @abstractmethod
    async def get_record_path_segments(
        self,
        record_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[str]:
        """Return individual record names from root ancestor to the given record.

        Unlike ``get_record_path`` (which joins names with ``/``), this
        returns each name as a separate list element so names that
        themselves contain ``/`` are preserved correctly. The chain is chosen
        by ``select_canonical_chain_names`` so every backend returns the same one.

        Returns an empty list when the record is not found. On a query failure
        returns an empty list, or raises when *raise_on_error* — callers that
        build storage paths must not mistake a failure for "no ancestors".
        """
        pass

    @abstractmethod
    async def get_descendant_virtual_record_ids(
        self,
        record_id: str,
        transaction: str | None = None,
    ) -> list[str]:
        """Return the distinct virtualRecordIds of every record below *record_id*
        along the canonical parent chain used by ``get_record_path_segments`` —
        i.e. the content stored under this record's storage path.

        Raises on a query failure: an empty list means "owns no content", which
        a storage move acts on.
        """
        pass

    @abstractmethod
    async def get_record_group_virtual_record_ids(
        self,
        record_group_id: str,
        transaction: str | None = None,
    ) -> list[str]:
        """Return the distinct virtualRecordIds of every record in *record_group_id*
        or in a record group nested beneath it -- the content stored under the
        group's storage prefix.

        Raises on a query failure: an empty list means "holds no content", which
        a storage move acts on.
        """
        pass

    @abstractmethod
    async def get_record_group_path(
        self,
        record_group_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[str]:
        """Return record group names from root ancestor to the given group (inclusive).

        Walks BELONGS_TO edges from the group through parent record groups;
        with several parents the chain is chosen by ``select_canonical_chain_names``.
        Returns an empty list when the group is not found. On a query failure
        returns an empty list, or raises when *raise_on_error*.
        """
        pass

    @abstractmethod
    async def get_file_record_by_id(
        self,
        record_id: str,
        transaction: str | None = None
    ) -> Optional['FileRecord']:
        """
        Get a file record by its internal ID.

        Args:
            record_id: Internal file record ID
            transaction: Optional transaction context

        Returns:
            Optional[FileRecord]: The file record, or None when the file or its
                record is not stored - never that the read failed.

        Raises:
            GraphQueryError: The file record could not be read. Callers act on
                None by treating the file as gone, so a failure reported as
                None would retire or skip a file that is still there.
        """
        pass

    # ==================== User Operations ====================

    @abstractmethod
    async def get_user_by_email(
        self,
        email: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
        org_id: str,
    ) -> Optional['User']:
        """
        Get the user of org ``org_id`` with this email address. The org is required:
        several organisations can hold a user with the same address, so an unscoped
        read could answer another org's user.

        None means there is no such user. A read that fails also answers None unless
        ``raise_on_error`` is set, which a caller needs when it would act on "no such
        user" (replacing a record's permissions without them, say).

        Args:
            email (str): User email
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: User data if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_users_by_emails(
        self,
        emails: list[str],
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
        org_id: str,
    ) -> dict[str, 'User']:
        """
        Get the users of org ``org_id`` whose email is any of ``emails``, in one query. The org is required: an address is
        unique only within an org, so an unscoped read could answer another org's user.

        Matching ignores case. The result maps each matched address, lowercased,
        to its user; an address with no user is absent, and no addresses give
        ``{}`` without a query. Scoping, and a failed read, follow
        :meth:`get_user_by_email`: a failed read answers ``{}`` unless
        ``raise_on_error`` is set.
        """
        pass

    @abstractmethod
    async def get_user_by_source_id(
        self,
        source_user_id: str,
        connector_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> Optional['User']:
        """
        Get a user by their source system ID.

        Args:
            source_user_id (str): User ID in source system
            connector_id (str): Connector ID
            transaction (Optional[Any]): Optional transaction context
            raise_on_error (bool): Raise a failed query instead of returning
                None, so a caller can tell "not found" from "could not read".

        Returns:
            Optional[Dict]: User data if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_user_by_user_id(
        self,
        user_id: str,
        *,
        raise_on_error: bool = False,
        org_id: str | None = None,
        transaction: str | None = None,
    ) -> dict | None:
        """
        Get a user by their internal user ID.

        Args:
            user_id (str): Internal user ID
            raise_on_error: raise when the lookup fails. Without it a failed
                lookup returns None, the same as a user that does not exist.
            org_id: when given, only a user of this organisation matches;
                an empty string matches no user.
            transaction: the caller's open transaction, to read in it; a caller
                that holds one passes it, or the read takes a second connection.

        Returns:
            Optional[Dict]: User data if found, None otherwise
        """
        pass

    @abstractmethod
    async def close_push_doors(self, org_id: str, user_ids: list[str]) -> int:
        """
        Close what these accounts could open in custom sources: every user node of the organisation that names one of
        them in ``userId``, ``pushOpenFor`` or ``pushCheck`` (``<account id>:<nonce>``, an attempt to open that is still
        under way) loses all its push fields in one write, which a store with an older users schema takes too. The
        grants stay on the node, closed, until the doors take them away. Raises when it cannot.

        Returns:
            int: how many nodes name one of the accounts
        """
        pass

    @abstractmethod
    async def apply_verified_user_email(
        self,
        user_id: str,
        org_id: str,
        email: str,
    ) -> dict | None:
        """
        Set the login graph user's email after Mongo accepted a verified change.

        Connector stub users that already hold this email are merged into the
        login user. Another real login userId with this email is a conflict.

        Returns:
            Dict with email and mergedStubKeys, or None if the login user is missing.
        """
        pass

    @abstractmethod
    async def get_graph_user_keys_by_mongo_user_ids_all_orgs(
        self,
        user_ids: list[str],
        *,
        chunk_size: int,
    ) -> dict[str, str]:
        """System-scope variant of ``get_graph_user_keys_by_mongo_user_ids`` for maintenance jobs that hold ids of every
        organisation (the service-account kind backfill). A Mongo ``userId`` is unique across organisations.

        Refuses (PermissionError) unless the ambient context is an explicit ``system(...)`` scope, so a request handler
        cannot run it. Returns the ids that were found, in any organisation; an id nobody holds is absent from the answer
        (it does not raise). On ArangoDB and Neo4j it is one lookup over the whole graph; on PostgreSQL, where every
        statement is bound to one organisation, it visits each active organisation in turn and joins the answers.
        The call sites are pinned by ``tests/unit/services/graph_db/test_system_scope_lookups_allowlist.py``.
        """
        pass

    @abstractmethod
    async def get_graph_user_keys_by_mongo_user_ids(
        self,
        user_ids: list[str],
        org_id: str | None = None,
        *,
        chunk_size: int,
        allow_missing: bool = False,
    ) -> dict[str, str]:
        """
        Look up graph user document keys for Mongo user IDs.

        Args:
            user_ids: Mongo user IDs (user.userId)
            org_id: Organization ID the users must belong to; required (a missing or empty
                value raises ValueError instead of matching users of any organization)
            chunk_size: Max IDs per graph query batch
            allow_missing: Return the ids that were found instead of raising when some are not

        Returns:
            Mapping of Mongo userId -> graph _key

        Raises:
            ValueError: If org_id is missing, or any user_id was not found in the graph for org_id
        """
        pass

    @abstractmethod
    async def get_account_type(
        self,
        org_id: str,
        is_external: bool = False,  # noqa: FBT001, FBT002
        transaction: str | None = None,
    ) -> str | None:
        """
        Get account type for an organization.

        Args:
            org_id: Organization ID
            is_external (bool): Filter by external flag (default False)
            transaction (Optional[str]): Optional transaction ID

        Returns:
            Optional[str]: Account type ('individual' or 'business'), or None
        """
        pass

    @abstractmethod
    async def get_connector_stats(
        self,
        org_id: str,
        connector_id: str,
        *,
        include_entities: bool = True,
    ) -> dict:
        """
        Get connector statistics for a specific connector.

        Args:
            org_id: Organization ID
            connector_id: Connector (app) ID
            include_entities: False when the caller does not read ``entitiesStatus``: a store
                may then skip its lookup per record and leave those counts at zero. Every
                other count is the same.

        Returns:
            Dict: success, message, data (stats and byRecordType)
        """
        pass

    @abstractmethod
    async def get_users(
        self,
        org_id: str,
        *,
        active: bool = True,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """
        Get all users in an organization.

        Args:
            org_id (str): Organization ID
            active (bool): Filter by active status
            raise_on_error (bool): Raise a failed query instead of returning ``[]``

        Returns:
            List[Dict]: List of users
        """
        pass

    @abstractmethod
    async def get_app_user_by_email(
        self,
        email: str,
        connector_id: str,
        transaction: str | None = None
    ) -> Optional['AppUser']:
        """
        Get an app-specific user by email.

        Args:
            email (str): User email
            connector_id (str): Connector ID
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: App user data if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_app_users(
        self,
        org_id: str,
        connector_id: str,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """
        Get all users for a specific connector in an organization.

        Args:
            org_id (str): Organization ID
            connector_id (str): Connector ID
            raise_on_error (bool): Raise a failed query instead of returning
                ``[]``, so a caller can tell "no users" from "could not read".

        Returns:
            List[Dict]: List of app users
        """
        pass

    @abstractmethod
    async def get_app_user_links(
        self, org_id: str, connector_id: str, transaction: str | None = None
    ) -> list[dict]:
        """Every user of the org linked to the connector with a source user id, guests
        included (``get_app_users`` lists org members only). Each item is
        ``{"id": <user key>, "sourceUserId": <id at the source>, "email": <the user's address>}``.
        Used to find the links to withdraw, and which account an address was linked to.
        Reads inside ``transaction`` when given. A failed read raises.
        """
        pass

    @abstractmethod
    async def list_user_knowledge_bases(
        self,
        user_id: str,
        org_id: str,
        skip: int,
        limit: int,
        search: str | None = None,
        permissions: list[str] | None = None,
        sort_by: str = "name",
        sort_order: str = "asc",
        transaction: str | None = None,
    ) -> tuple[list[dict], int, dict]:
        """
        List knowledge bases with pagination, search, and filtering.
        Includes both direct user permissions and team-based permissions.

        Args:
            user_id: User ID
            org_id: Organization ID
            skip: Pagination skip
            limit: Pagination limit
            search: Optional search term for KB name
            permissions: Optional filter by permission roles
            sort_by: Sort field (name, createdAtTimestamp, updatedAtTimestamp, userRole)
            sort_order: Sort direction (asc, desc)
            transaction: Optional transaction ID

        Returns:
            Tuple of (list of KB dicts, total count, available_filters dict). Each KB's
            ``folders`` holds at most ``KB_LIST_FOLDERS_CAP`` of its folders, the first
            by id, and ``foldersTruncated`` is True when it has more.
        """
        pass

    @abstractmethod
    async def get_kb_children(
        self,
        kb_id: str,
        skip: int,
        limit: int,
        level: int = 1,
        search: str | None = None,
        record_types: list[str] | None = None,
        origins: list[str] | None = None,
        connectors: list[str] | None = None,
        indexing_status: list[str] | None = None,
        sort_by: str = "name",
        sort_order: str = "asc",
        transaction: str | None = None,
    ) -> dict:
        """
        Get KB root contents with folders_first pagination.

        Returns:
            Dict with success, container, folders, records, totalCount, counts,
            availableFilters, paginationMode; or { success: False, reason: str }.
            A KB that is not there is reported as code 404 — callers decide what
            the reader sees from that code, never from the words in `reason`,
            which on any other failure is exception text.
        """
        pass

    @abstractmethod
    async def get_folder_children(
        self,
        kb_id: str,
        folder_id: str,
        skip: int,
        limit: int,
        level: int = 1,
        search: str | None = None,
        record_types: list[str] | None = None,
        origins: list[str] | None = None,
        connectors: list[str] | None = None,
        indexing_status: list[str] | None = None,
        sort_by: str = "name",
        sort_order: str = "asc",
        transaction: str | None = None,
    ) -> dict:
        """
        Get folder contents with folders_first pagination.

        Returns:
            Dict with success, container, folders, records, totalCount, counts,
            availableFilters, paginationMode; or { success: False, reason: str }.
            A folder that is not there is reported as code 404 — callers decide
            what the reader sees from that code, never from the words in
            `reason`, which on any other failure is exception text.
        """
        pass

    @abstractmethod
    async def kb_exists(self, kb_id: str) -> bool:
        """Return True if a KB document with this id exists, regardless of permissions."""
        pass

    @abstractmethod
    async def get_knowledge_base(
        self,
        kb_id: str,
        user_id: str,
        transaction: str | None = None,
    ) -> dict | None:
        """Get knowledge base with user permissions."""
        pass

    @abstractmethod
    async def update_knowledge_base(
        self,
        kb_id: str,
        updates: dict,
        transaction: str | None = None,
    ) -> bool:
        """Update knowledge base."""
        pass


    @abstractmethod
    async def _validate_folder_creation(self, kb_id: str, user_id: str, org_id: str | None = None) -> dict:
        """Shared validation logic for folder creation."""
        pass

    @abstractmethod
    async def find_folder_by_name_in_parent(
        self,
        kb_id: str,
        folder_name: str,
        parent_folder_id: str | None = None,
        exclude_folder_id: str | None = None,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> dict | None:
        """Find a folder by name within a specific parent (KB root or folder).
        
        Args:
            kb_id: Knowledge base ID
            folder_name: Name to search for
            parent_folder_id: Parent folder ID, or None for KB root
            exclude_folder_id: Optional folder ID to exclude from results (for rename operations)
            transaction: Optional transaction ID
            raise_on_error: Raise a failed lookup instead of returning None, which
                reads as "no such folder"
        """
        pass

    @abstractmethod
    async def find_file_by_name_in_parent(
        self,
        kb_id: str,
        file_name: str,
        mime_type: str,
        parent_folder_id: str | None = None,
        exclude_record_id: str | None = None,
        transaction: str | None = None,
    ) -> dict | None:
        """Find a file by name and mime type within a specific parent (KB root or folder).
        
        Args:
            kb_id: Knowledge base ID
            file_name: Name to search for
            mime_type: MIME type to match
            parent_folder_id: Parent folder ID, or None for KB root
            exclude_record_id: Optional record ID to exclude from results (for rename/move operations)
            transaction: Optional transaction ID
        """
        pass


    @abstractmethod
    async def validate_folder_in_kb(
        self,
        kb_id: str,
        folder_id: str,
        transaction: str | None = None,
        *,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> bool:
        """Validate that a folder exists, belongs to the KB and matches *visibility*.

        LIVE, the default, refuses a folder in the trash, which is never a place to
        put something. DELETED tells a folder in the trash from one that is not
        there, so the caller can say which.
        """
        pass





    @abstractmethod
    async def create_kb_permissions(
        self,
        kb_id: str,
        requester_id: str,
        user_ids: list[str],
        team_ids: list[str],
        role: str,
    ) -> dict:
        """Create KB permissions for users and teams."""
        pass

    @abstractmethod
    async def count_kb_owners(
        self,
        kb_id: str,
        transaction: str | None = None,
        *,
        besides: Sequence[str] = (),
    ) -> int:
        """The active users who own a knowledge base: a removed or deactivated one manages nothing, and a team owns none.

        ``besides`` are the graph keys of users who do not count: owners about to lose the role. The answer is then how
        many active owners stay. A failed read answers 0.
        """
        pass

    @abstractmethod
    async def set_project_files_team_level(
        self, kb_id: str, team_ids: list[str], role: str, org_id: str, *, only_missing: bool,
    ) -> list[str]:
        """Set what existing grants of ``team_ids`` on a project's file collection give; the teams changed.

        Creates no grant, and touches no other collection and nothing outside ``org_id``. With ``only_missing``
        a grant that names a level keeps it, also one written at the same moment. A failure raises."""

    @abstractmethod
    async def limit_project_files_access(
        self, kb_id: str, org_id: str, users: Mapping[str, str], teams: Mapping[str, str], transaction: str | None = None,
    ) -> dict[str, int] | None:
        """Take away what users, teams and the organization hold on a project's file collection beyond ``users`` (user id to highest role)
        and ``teams`` (team id to highest level, ``common.project_files_limit``), deactivated people's grants included. Never adds a grant or raises a role.

        One transaction, its grants locked before they are judged. Returns ``{closed, lowered, ownersLeft, owned}``, ``owned`` when
        the owner ``users`` names holds the role. Until they do, the organization's other owners stay; none does when ``users`` names no
        owner. None when ``org_id`` has no such project collection. A failure raises."""

    @abstractmethod
    async def remove_kb_permission(
        self,
        kb_id: str,
        user_ids: list[str],
        team_ids: list[str],
        transaction: str | None = None,
    ) -> bool:
        """Remove permissions for multiple users and teams from a KB."""
        pass

    @abstractmethod
    async def get_user_kb_permission(
        self,
        kb_id: str,
        user_id: str,
        transaction: str | None = None,
        *,
        org_id: str | None = None,
    ) -> str | None:
        """Get user's permission role on a KB (direct or via team). The user, the KB and any team must be of ``org_id`` (else the
        request's bound org); with none the answer is None."""
        pass


    @abstractmethod
    async def is_record_folder(self, record_id: str, transaction: str | None = None) -> bool:
        """Return True if the record is a folder (has FILES doc with isFile false)."""
        pass

    @abstractmethod
    async def get_record_parent_info(
        self,
        record_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> dict | None:
        """Get parent folder/kb info for a record; None at the root. A failed read answers None too, unless
        ``raise_on_error``."""
        pass

    @abstractmethod
    async def is_record_descendant_of(
        self,
        record_id: str,
        ancestor_id: str,
        transaction: str | None = None,
    ) -> bool:
        """Return True if record is a descendant of ancestor (folder)."""
        pass

    @abstractmethod
    async def get_folder_depth(
        self,
        folder_id: str,
        transaction: str | None = None,
    ) -> int:
        """Nesting depth of a folder through PARENT_CHILD edges (1 = no parent folder)."""
        pass

    @abstractmethod
    async def get_folder_subtree_height(
        self,
        folder_id: str,
        folder_mime_types: list[str],
        transaction: str | None = None,
    ) -> int:
        """Levels of sub-folders below a folder through PARENT_CHILD edges (0 = none)."""
        pass

    @abstractmethod
    async def delete_parent_child_edge_to_record(
        self,
        record_id: str,
        transaction: str | None = None,
    ) -> bool:
        """Delete the incoming PARENT_CHILD edge to a record."""
        pass



    @abstractmethod
    async def get_kb_permissions(
        self,
        kb_id: str,
        user_ids: list[str] | None = None,
        team_ids: list[str] | None = None,
        transaction: str | None = None,
    ) -> dict[str, dict[str, str]]:
        """Get current roles for users and teams on a KB."""
        pass

    @abstractmethod
    async def update_kb_permission(
        self,
        kb_id: str,
        requester_id: str,
        user_ids: list[str],
        team_ids: list[str],
        new_role: str,
        transaction: str | None = None,
    ) -> dict | None:
        """Update permissions for users/teams on a KB."""
        pass

    @abstractmethod
    async def list_kb_permissions(
        self,
        kb_id: str,
        transaction: str | None = None,
    ) -> list[dict]:
        """List all permissions for a KB with entity details."""
        pass

    @abstractmethod
    async def list_accessible_artifacts(
        self,
        user_id: str,
        org_id: str,
        skip: int,
        limit: int,
        search: str | None,
        artifact_types: list[str] | None,
        conversation_id: str | None,
        date_from: int | None,
        date_to: int | None,
        sort_by: str,
        sort_order: str,
        ownership: str = "all",
        *,
        with_counts: bool = True,
    ) -> tuple[list[dict], dict[str, int]]:
        """Permission-first listing of user-visible artifacts.

        ``user_id`` is the graph user key (``_key`` / ``id``), not the
        external auth ``userId``. The caller resolves that key first.

        ``ownership`` narrows the page: ``mine`` keeps the user's OWNER edges,
        ``shared`` every other role, anything else keeps both. The second
        element is ``{"mine": n, "shared": n}`` counted with every filter but
        ``ownership``, so one call yields the count of each gallery tab.
        ``with_counts=False`` skips that query and returns an empty dict, for a
        caller that counts the rows itself.

        Display-policy filters must run in the query (not post-fetch) so
        pagination totals stay correct:

        - ``recordType == ARTIFACT``
        - ``orgId`` match, ``isDeleted != true``
        - ``visibility`` is ``VISIBLE`` or missing
        - ``isTemporary != true``
        - ``artifactType != TOOL_RESULT``

        Store and query failures must propagate. An empty result means "nothing
        visible", so swallowing an error here would show up as an empty gallery.
        """
        pass

    @abstractmethod
    async def get_artifact_detail(
        self,
        user_id: str,
        org_id: str,
        artifact_id: str,
    ) -> dict | None:
        """Return one artifact the user can access, or None to hide existence.

        Same identity and display-policy contract as
        ``list_accessible_artifacts``. ``None`` means not found or not visible;
        store and query failures must propagate rather than return ``None``.
        """
        pass

    async def get_artifact_details(self, user_id: str, org_id: str, artifact_ids: Sequence[str]) -> list[dict]:
        """``get_artifact_detail`` for each of ``artifact_ids``, in no order, one that it hides left out. Neo4j and
        PostgreSQL read them in one statement, however many there are, and of two edges of the user give the OWNER's row.
        ArangoDB keeps this body, a read for each. A failed read raises."""
        found = [await self.get_artifact_detail(user_id, org_id, artifact_id) for artifact_id in dict.fromkeys(artifact_ids)]
        return [row for row in found if row]

    async def get_record_grants(self, record_ids: Sequence[str], transaction: str | None = None) -> dict[str, list[dict]]:
        """The permission edges onto each of these records, as ``get_edges_to_node`` gives them; a record without any may be
        left out. In one statement on Neo4j and PostgreSQL; ArangoDB keeps this body, a read for each. A failed read raises."""
        return {
            record_id: await self.get_edges_to_node(
                f"{CollectionNames.RECORDS.value}/{record_id}", CollectionNames.PERMISSION.value, transaction, raise_on_error=True)
            for record_id in dict.fromkeys(record_ids)
        }

    # ==================== Group Operations ====================

    @abstractmethod
    async def get_user_group_by_external_id(
        self,
        connector_id: str,
        external_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> Optional['AppUserGroup']:
        """
        Get a user group by external ID.

        Args:
            connector_id (str): Connector ID
            external_id (str): External group ID
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: Group data if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_user_groups(
        self,
        connector_id: str,
        org_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list['AppUserGroup']:
        """
        Get all user groups for a connector in an organization.

        Args:
            connector_id (str): Connector ID
            org_id (str): Organization ID
            transaction (Optional[Any]): Optional transaction context

        Returns:
            List[Dict]: List of user groups
        """
        pass

    async def get_user_directory_groups(
        self,
        user_id: str,
        org_id: str,
        app_names: Sequence[str] | None = None,
        limit: int = 1000,
    ) -> list[dict[str, str]]:
        """The directory groups a PipesHub user belongs to, as synced by connectors.

        Follows the user and, through ``AUTHENTICATED_AS``, the source-system
        account they signed a connector in as (the synced Entra user is a
        different node from the PipesHub login), to the groups those accounts are
        members of. Each row is ``{"id", "externalId", "name", "connectorId",
        "appName"}``, ``externalId`` being the group's id in the source system.

        Not abstract: a backend with no directory sync has nothing to return, and
        the identity resolvers treat an empty answer as "unknown", not "none".
        """
        return []

    @abstractmethod
    async def batch_upsert_people(
        self,
        people: list[Person],
        transaction: str | None = None
    ) -> None:
        """
        Upsert people to PEOPLE collection.

        Args:
            people (List[Person]): List of Person entities
            transaction (Optional[Any]): Optional transaction context

        Returns:
            None
        """
        pass

    @abstractmethod
    async def get_person_by_email(
        self,
        email: str,
        org_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> Optional['Person']:
        """
        Get a person by (org_id, email) — Person's business key, same as User's.

        A read that fails answers None unless ``raise_on_error`` is set.

        Args:
            email (str): Email address; matched case-insensitively
            org_id (str): Owning org; required, same as any other org-scoped lookup
            transaction (Optional[str]): Optional transaction context

        Returns:
            Optional[Person]: The person, or None
        """
        pass

    @abstractmethod
    async def upsert_person_by_email(
        self,
        person: Person,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> str | None:
        """
        Upsert a Person keyed on (org_id, email), returning the id of the surviving node.

        A write that fails answers None unless ``raise_on_error`` is set.

        Callers must use the returned id rather than ``person.id``: on a match the
        existing node wins and its id is what every edge must point at. Never updates
        an existing node, so a caller that knows only an email cannot blank names or
        phone numbers written by a richer source.

        Args:
            person (Person): The person to insert if no match exists; carries its own
                org_id
            transaction (Optional[str]): Optional transaction context

        Returns:
            Optional[str]: Surviving person id, or None on failure
        """
        pass


    @abstractmethod
    async def get_person_by_source_key(
        self, source_key: str, org_id: str, transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> Optional['Person']:
        """The Person keyed (org_id, source_key) — see ``Person.source_key`` — or
        None. A read that fails answers None unless ``raise_on_error`` is set."""
        pass

    @abstractmethod
    async def upsert_person_by_source_key(
        self,
        person: Person,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> str | None:
        """Upsert a Person a source names without an email, keyed on
        (org_id, source_key), returning the id of the surviving node.

        Same contract as :meth:`upsert_person_by_email`: callers use the
        returned id, an existing node is never updated, and a failed write
        answers None unless ``raise_on_error`` is set.
        """
        pass

    @abstractmethod
    async def get_people_by_source_key_range(
        self, org_id: str, prefix: str, *, after_key: str = "", limit: int = 500,
    ) -> list[dict[str, Any]]:
        """A page of the persons of ``org_id`` whose source key starts with ``prefix``, in source key order after
        ``after_key``, at most ``limit`` and any more that share the page's last key: ``{"id", "sourceKey", "email", "createdAtTimestamp",
        "updatedAtTimestamp"}`` each. A range read on the ``(orgId, sourceKey)`` index where the store has one, so a
        prefix that names nobody costs one index seek. For the people merge job. A failed read raises."""
        pass

    @abstractmethod
    async def get_people_by_source_keys(self, org_id: str, source_keys: list[str]) -> list[dict[str, Any]]:
        """The persons of ``org_id`` stored under one of ``source_keys`` (exact keys), in the row shape of
        :meth:`get_people_by_source_key_range`. A failed read raises."""
        pass

    @abstractmethod
    async def get_connector_accounts(
        self, org_id: str, connector_id: str, *, node_ids: list[str] | None = None,
        source_ids: list[str] | None = None, source_keys: list[str] | None = None,
    ) -> list[dict[str, str]]:
        """The accounts of ``connector_id`` that people of ``org_id`` hold, matched by the person or by the account:

        - a membership: each ``userAppRelation`` to the connector's app that carries a ``sourceUserId``, from a user of
          the org (as :meth:`get_user_by_source_id` reads one) or from a person of the org (an external collaborator,
          as :meth:`ensure_app_membership` writes one), for a node in ``node_ids`` or a ``sourceUserId`` in
          ``source_ids``: ``{"collection": "users" or "person", "id", "sourceUserId"}``;
        - an outsider's key: each person of the org in ``node_ids``, or stored under one of ``source_keys`` (exact
          keys), with its ``sourceKey``: ``{"collection": "person", "id", "sourceKey"}``. Which keys are this
          connector's is the caller's to say (``connectors.core.interfaces.connector.identity``).

        Bounded by what is asked: one read of each side, never one per id. Nothing asked reads nothing. A failed read
        raises: an account read as "nobody" would turn a record that names the person into a miss.
        """
        pass

    @abstractmethod
    async def mark_people_merged(
        self, org_id: str, into_id: str, from_ids: list[str], *, source_key: str, holder_id: str | None,
    ) -> dict[str, Any] | None:
        """Phase 1 of a people merge, in one transaction: each person of ``from_ids`` that has no email, is not
        marked already and holds no edge other than ``entityRelations`` is taken off its lookup key (stored under
        ``"~merged:<into_id>:<its id>"``, its ``updatedAtTimestamp`` the time it was marked), so no reader finds it
        again; persons already marked into one of them are re-pointed at ``into_id``; and ``into_id`` is stored
        under ``source_key``. Its edges stay where they are: :meth:`move_merged_person_relations` moves them.

        ``holder_id`` is the person the caller read under ``source_key`` (None for nobody). When another person
        holds it now, or the holder can be neither the survivor nor marked, nothing is written and None is
        returned: the job reads the group again on its next run. Nothing is written either when nothing would
        change. Returns ``{"marked": [ids], "rekeyed": bool}``. A failure raises and writes nothing."""
        pass

    @abstractmethod
    async def move_merged_person_relations(self, org_id: str, from_id: str, into_id: str, *, limit: int) -> int | None:
        """Phase 2 of a people merge, one bounded batch in one transaction: up to ``limit`` ``entityRelations``
        edges of the person ``from_id`` (marked into ``into_id`` by :meth:`mark_people_merged`), in either
        direction, are moved to ``into_id``: an edge ``into_id`` already has (same other end, direction and edge
        type, a missing edge type included) or one that would join ``into_id`` to itself is dropped instead.
        Returns how many edges left ``from_id`` (0: none left, or a store that skips records another writer holds
        has skipped them all; ``from_id`` then keeps those edges for the next run), or None when ``from_id`` is not marked into
        ``into_id`` or ``into_id`` is no live person of the org, and then writes nothing."""
        pass

    @abstractmethod
    async def delete_merged_person(self, org_id: str, person_id: str) -> bool:
        """Delete the person ``person_id`` only if it is marked merged and has no edge of any kind, in one
        transaction. Returns whether it was deleted."""
        pass

    @abstractmethod
    async def ensure_app_membership(
        self,
        principal_id: str,
        principal_collection: str,
        connector_id: str,
        *,
        is_external: bool,
        source_user_id: str | None = None,
        transaction: str | None = None,
    ) -> None:
        """
        Ensure a principal (user or person) has a membership edge to an app.

        Create-only: an existing edge is left untouched, so this can never downgrade a
        real member to an external collaborator.

        Args:
            principal_id (str): User or person key
            principal_collection (str): CollectionNames.USERS or CollectionNames.PEOPLE
            connector_id (str): Target app id
            is_external (bool): True when the principal reached this app only through a
                share rather than app membership
            source_user_id (Optional[str]): Source-system user id, when known
            transaction (Optional[str]): Optional transaction context

        Returns:
            None
        """
        pass

    @abstractmethod
    async def lock_external_app_memberships(
        self,
        grants: list[tuple[str, str, str, str]],
        transaction: str | None = None,
        *,
        lock: bool = True,
    ) -> list[tuple[str, str, str]]:
        """
        Hold, until the transaction ends, the flagged (``isExternalUser``) app memberships
        that the grants would keep (with ``lock=False``, only read them): the lock ``reap_stale_external_app_relations`` takes
        before it decides. A grant writer calls it before writing the grants, so a reaper
        either waits for them to commit and sees them, or decided before they existed.

        Each grant is ``(holder collection, holder, target collection, target)``. A user or
        person holder's own membership of the target's app is held (of every app when the
        target is a group, role or team: what the membership hop grants is not known
        here); for a group, role or team holder of a record or record group, its members'
        memberships of the target's app.

        Nothing is locked or written for a principal with no flagged membership. Raises on
        failure.

        Returns:
            The memberships held, as ``(principal collection, principal, app)``, sorted.
        """
        pass

    @abstractmethod
    async def external_memberships_kept(self, memberships: list[tuple[str, str, str]], transaction: str | None = None) -> list[tuple[str, str, str]]:
        """Of the flagged memberships (principal collection, principal, app), those a grant chain keeps, as the reaper decides it: the principal's
        USER grant on a live record or record group of the app, or its USER membership of a group, role or team holding one."""

    @abstractmethod
    async def stash_external_memberships(self, record_ids: list[str], transaction: str | None = None) -> int:
        """On each permission edge into the records (trashed, in this transaction), note the principals whose flagged (external-collaborator) app
        membership of the record's app the grant keeps, as ``keptExternal`` ("collection/key" each): the grant's own holder (a USER grant from a
        user or person), or a group's, role's or team's members (USER permission). The reaper may remove those memberships while the record is in
        the trash, where its grants keep nothing. Returns the number of edges noted."""

    @abstractmethod
    async def restore_external_memberships(self, record_ids: list[str], transaction: str | None = None) -> list[tuple[str, str, str]]:
        """For the restored records, the noted principals (``stash_external_memberships``) whose grant still keeps them: the edge's own holder, or a
        member of it still. As (principal collection, principal, app); the notes are cleared. A principal whose grant or group membership went
        while the record was in the trash is not returned."""

    @abstractmethod
    async def lock_grant_apps(
        self,
        targets: Sequence[tuple[str, str]],
        transaction: str | None = None,
        *,
        lock_held: set[str] | None = None,
    ) -> None:
        """
        Hold, until the transaction ends, the app locks of the nodes ``targets`` (collection, key) as a write that can make a grant chain count
        does (``common.grant_locks``): the app of a record, record group, group or role is its ``connectorId``, a team's (or one without a
        connector's) every app of the org. The reaper of an app holds the same lock exclusively before it decides. Raises on failure.
        """
        pass

    @abstractmethod
    async def migrate_person_to_user(
        self,
        email: str,
        user_key: str,
        org_id: str,
        transaction: str | None = None,
    ) -> str | None:
        """
        Promote a Person to a User by moving its collaborator edges onto that User.

        A Person carrying any CRM edge (lead/contact/memberOf) splits rather than merges:
        the collaborator edges move but the Person node survives holding its CRM edges,
        because a Salesforce contact is a separate thing from a platform identity that
        happens to share an address. A Person with no CRM edge is deleted once emptied.

        Must be idempotent: a second run finds nothing left to move.

        Args:
            email (str): Email identifying the Person; matched against the normalised form
            user_key (str): Key of the already-existing User to move the edges onto
            org_id (str): Owning org of the Person being migrated; required, same as
                get_person_by_email
            transaction (Optional[str]): Optional transaction context

        Returns:
            Optional[str]: PersonMigrationMode.MIGRATED or .SPLIT, or None when no Person
                exists for the email - the ordinary case, not an error.
        """
        pass

    @abstractmethod
    async def reap_stale_external_app_relations(
        self,
        connector_id: str,
        transaction: str | None = None,
    ) -> int:
        """
        Drop `isExternalUser` membership edges whose underlying grant is gone, plus any
        Person the removal left with no edges at all.

        The "still has a grant" test must mirror the candidate collection used by browse
        hoisting, including the group/role/team hop - otherwise this reaps collaborators
        whose access is real and their records vanish from the tree.

        Only flagged edges are considered, so a real app member is never at risk.

        It holds the app's lock exclusively (``common.grant_locks``) before it decides, until its transaction ends: every grant writer of
        the app holding it has committed or rolled back by then.

        Args:
            connector_id (str): App whose membership edges to sweep
            transaction (Optional[str]): Optional transaction context

        Returns:
            int: Number of orphaned Person nodes removed
        """
        pass

    @abstractmethod
    async def get_app_role_by_external_id(
        self,
        connector_id: str,
        external_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> Optional['AppRole']:
        """
        Get an app role by external ID.

        Args:
            connector_id (str): Connector ID
            external_id (str): External role ID
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: Role data if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_app_creator_user(
        self,
        connector_id: str,
        transaction:str | None=None
    )->Optional['User']:
        """
        Resolve the creator of an App/Connector by connectorId, using the
        `createdBy` field on the app document to fetch the user from `users`.

        Args:
            connector_id: Connector/App id (_key)
            transaction: Optional transaction context

        Returns:
            User if found, otherwise None
        """
        pass
    # ==================== Organization Operations ====================

    async def delete_org_data_page(self, org_id: str, budget: int) -> int:
        """Delete up to about ``budget`` nodes of one deleted org, with every edge around them, the org node last.

        Returns how many nodes it removed; 0 means nothing of the org is left. Run it again until it answers 0. Only for
        an org that is being erased: nothing here checks that the org is deleted. Not abstract: the default walks every
        vertex collection the store has (``list_node_collections``) with the generic primitives
        (``common/org_delete.py``); a provider may override it with a faster statement that meets the same contract."""
        from app.services.graph_db.common.org_delete import sweep_org_page

        return await sweep_org_page(self, org_id, budget)

    async def count_org_nodes(self, org_id: str) -> int:
        """The org's nodes that ``delete_org_data_page`` still has to remove (nodes only, never edges): those that carry
        its id or only name one of its connectors, its external organisations, the type documents that go with its
        records, and its org node; 0 once ``delete_org_data_page`` is done."""
        from app.services.graph_db.common.org_delete import count_org_nodes_generic

        return await count_org_nodes_generic(self, org_id)


    @abstractmethod
    async def get_all_orgs(
        self,
        *,
        active: bool = True,
        is_external: bool = False,
        transaction: str | None = None,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """
        Get all organizations.

        Args:
            active (bool): Filter by active status
            is_external (bool): Filter by external flag (default False)
            transaction (Optional[str]): Optional transaction ID
            raise_on_error (bool): Raise a failed read instead of answering
                [], which is also the answer for an install with no orgs

        Returns:
            List[Dict]: List of organizations
        """
        pass

    @abstractmethod
    async def get_departments(
        self,
        org_id: str | None = None,
        transaction: str | None = None
    ) -> list[str]:
        """
        Get all departments that either have no org_id or match the given org_id.

        Args:
            org_id (Optional[str]): Organization ID to filter departments
            transaction (Optional[str]): Optional transaction ID

        Returns:
            List[str]: List of department names
        """
        pass

    @abstractmethod
    async def get_org_apps(
        self,
        org_id: str,
        *,
        active_only: bool = True,
        app_type: str | None = None,
        raise_on_error: bool = False,
        app_ids: list[str] | None = None,
        transaction: str | None = None,
    ) -> list[dict]:
        """
        Get all apps for an organization.

        Args:
            org_id (str): Organization ID
            active_only: When True (default), only apps with isActive true.
            app_type: Only apps of this type, filtered in the database.
            app_ids: Only these apps, filtered in the database; an id that is
                not one of the organization's apps is not returned.
            raise_on_error: Raise instead of answering [] when the listing fails,
                for a caller that must tell "none" from "unknown".
            transaction: The caller's open transaction, to read in it.

        Returns:
            List[Dict]: List of apps
        """
        pass

    # ==================== KB Apps Migration (legacy recordGroup -> app) ====================

    @abstractmethod
    async def get_legacy_kb_record_groups(self, org_id: str) -> list[dict]:
        """
        Get every legacy KB stored as a recordGroups document for this org
        (groupType == "KB" / connectorName == "KB"), from the pre-migration
        data model where each KB was a recordGroup under a shared per-org hub
        app instead of its own app instance.

        Args:
            org_id (str): Organization ID

        Returns:
            List[Dict]: Legacy KB recordGroup documents (full docs, including
                        _key/id, groupName, createdBy, createdAtTimestamp,
                        updatedAtTimestamp).
        """
        pass

    @abstractmethod
    async def migrate_legacy_kb_to_app(
        self,
        kb_record_group: dict,
        org_id: str,
        resolved_creator_key: str | None,
    ) -> dict:
        """
        Migrate a single legacy KB from a recordGroups document to its own
        apps document, reusing the same key. Retargets every PERMISSION,
        BELONGS_TO, and INHERIT_PERMISSIONS edge that pointed at the old
        recordGroup to point at the new app instead, updates every record's
        connectorId to the KB's own app key, creates the new
        orgAppRelation/userAppRelation edges, and deletes the old recordGroup
        document plus its own outbound belongsTo edge to the old shared hub
        app.

        Args:
            kb_record_group (dict): The legacy recordGroup document (from
                        get_legacy_kb_record_groups).
            org_id (str): Organization ID.
            resolved_creator_key (Optional[str]): The creator's graph user
                        key, already resolved from whichever identifier space
                        the old `createdBy` value was in. If None, the app
                        doc is still created but no userAppRelation edge is
                        added for the creator.

        Returns:
            Dict: {"success": bool, "reason": Optional[str]}
        """
        pass

    @abstractmethod
    async def count_legacy_kb_record_groups(self, org_id: str) -> int:
        """
        Count remaining legacy KB recordGroups for this org — used to decide
        whether it's safe to delete the org's old shared hub app (only once
        this returns 0).

        Args:
            org_id (str): Organization ID

        Returns:
            int: Number of remaining legacy KB recordGroups.
        """
        pass

    @abstractmethod
    async def delete_kb_hub_app(self, org_id: str) -> bool:
        """
        Delete the org's legacy shared KB hub app (apps/knowledgeBase_{orgId})
        plus its orgAppRelation edge and every userAppRelation edge pointing
        to it. Only call once count_legacy_kb_record_groups(org_id) == 0.
        Safety-checks that nothing still references the hub app before
        deleting; logs and skips the delete (returns False) if something
        unexpected still points at it.

        Args:
            org_id (str): Organization ID

        Returns:
            bool: True if the hub app was deleted (or didn't exist), False if
                        the delete was skipped due to unexpected references.
        """
        pass

    @abstractmethod
    async def migrate_agent_hub_knowledge(self, org_id: str) -> dict:
        """
        Expand any agent knowledge source that still points at the legacy
        shared KB hub app (apps/knowledgeBase_{orgId}) into one knowledge
        source per current per-KB app for this org, preserving the original
        "search across all my collections" intent. migrate_legacy_kb_to_app
        only retargets edges owned by the recordGroup being migrated — it
        never touches AgentKnowledge nodes, which reference apps by a plain
        connectorId string rather than a graph edge, so this is a separate
        step. Must run before delete_kb_hub_app removes the hub app, or the
        reference becomes unrecoverable.

        Args:
            org_id (str): Organization ID

        Returns:
            Dict: {"agents_migrated": int, "knowledge_nodes_created": int}
        """
        pass

    @abstractmethod
    async def find_duplicate_records(
        self,
        record_key: str,
        md5_checksum: str,
        org_id: str,
        record_type: str | None = None,
        size_in_bytes: int | None = None,
        transaction: str | None = None,
    ) -> list[dict]:
        """
        Find duplicate records based on MD5 checksum, scoped to a single org.

        Live records only: a trashed record's vectors are gone, so a new copy
        that took its COMPLETED status would end up with no vectors.

        Deliberately does NOT filter by connector: dedup decisions need to see
        duplicates from *other* connectors too, so the caller can decide whether
        the duplicate resolves to the same vector collection (skip indexing) or
        a different one (index anyway) — narrowing this query to one connector
        would hide the cross-connector case entirely. Each returned record is
        the full RECORDS document, so callers already have connectorId,
        connectorName, and orgId without any extra round trip.

        ``org_id`` is required and always applied: two orgs holding
        byte-identical content must never be treated as duplicates of each
        other — matching cross-org would leak one org's virtualRecordId,
        summaryDocumentId, and graph relationships onto another org's record.

        Args:
            record_key (str): The key of the current record to exclude from results
            md5_checksum (str): MD5 checksum of the record content
            org_id (str): Restrict dedup matching to this org only
            record_type (Optional[str]): Optional record type to filter by
            size_in_bytes (Optional[int]): Optional file size in bytes to filter by
            transaction (Optional[str]): Optional transaction ID

        Returns:
            List[Dict]: List of duplicate records that match the criteria
        """
        pass

    @abstractmethod
    async def find_next_queued_duplicate(
        self,
        record_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> dict | None:
        """
        Find the next QUEUED duplicate record with the same md5 hash.
        Works with all record types by querying the RECORDS collection directly.
        Only a live record is returned; the reference record may be in the trash.

        Args:
            record_id (str): The record ID to use as reference for finding duplicates
            transaction (Optional[str]): Optional transaction ID

        Returns:
            Optional[Dict]: The next queued record if found, None otherwise
        """
        pass

    @abstractmethod
    async def update_queued_duplicates_status(
        self,
        record_id: str,
        new_indexing_status: str,
        virtual_record_id: str | None = None,
        transaction: str | None = None,
        reason: str | None = None,
        *,
        entities_owed: bool = False,
        promoted_ids: list[str] | None = None,
        run_md5: str | None,
    ) -> int:
        """
        Find all QUEUED duplicate records with the same md5 hash and update their status.

        One SET writes the status, the vrid (with COMPLETED only: a copy that takes EMPTY or a failure
        keeps its own), ``hasIndexedCopy`` and ``copy_enrichment_fields(...)``
        (the owed markers and their due times, ``entities_owed`` when named-entity extraction is
        enabled) on every promoted row, only on rows that are still QUEUED. A twin whose classification
        is still pending does not hold its copies back.

        Scoped to the reference record's org; a reference record with no
        orgId updates nothing.

        Args:
            record_id (str): The record ID to use as reference for finding duplicates
            new_indexing_status (str): The new indexing status to set
            virtual_record_id (Optional[str]): Optional virtual record ID to set
            transaction (Optional[str]): Optional transaction ID
            reason (Optional[str]): Optional failure/status reason to set on duplicates
            promoted_ids (Optional[list[str]]): When given, the ids of the duplicates this call
                updated are appended to it (the reference record is never among them)
            run_md5 (Optional[str]): The checksum of the content the status is about. Nothing is updated when the reference
                record holds other content by now, or when it is None: no file gets a result of unknown content

        When at least one duplicate is promoted to COMPLETED or EMPTY, the
        reference record is marked ``duplicateReconcilePending`` in the same
        batch, with ``duplicateReconcileDueAt`` set
        ``DUPLICATE_RECONCILE_GRACE_MS`` ahead and its attempt count reset, so
        a crash before its taxonomy is copied is repaired by the retry sweep.

        Returns:
            int: Number of records updated
        """
        pass

    @abstractmethod
    async def copy_document_relationships(
        self,
        source_key: str,
        target_key: str,
        transaction: str | None = None,
        *,
        fence: CopyFence | None = None,
    ) -> bool:
        """
        Copy all relationships (edges) from source document to target document.
        This includes departments, categories, subcategories, languages, and topics.

        Args:
            source_key (str): Key/ID of the source document
            target_key (str): Key/ID of the target document
            transaction (Optional[str]): Optional transaction ID
            fence (Optional[CopyFence]): with it, edges are read and written only while the target holds
                ``fence.target_rev`` and the source ``fence.source_rev`` (the empty revision for a record with
                none); a copy the fence refuses writes nothing and returns False

        Returns:
            bool: True if successful, False otherwise
        """
        pass

    # ==================== Permission Operations ====================

    @abstractmethod
    async def batch_upsert_records(
        self,
        records: list,
        transaction: str | None = None,
        *,
        release_trashed_external_ids: bool = False,
    ) -> None:
        """
        Batch upsert records (base record + specific type + IS_OF_TYPE edge).

        High-level method that handles:
        1. Upserting base record to records collection
        2. Upserting specific type (files, mails, etc.)
        3. Creating IS_OF_TYPE edges

        Args:
            records (List[Record]): List of Record objects
            transaction (Optional[Any]): Optional transaction context
            release_trashed_external_ids: Records in the trash in the same
                connector that hold a record's external id give it up, keeping
                it in ``trashedExternalRecordId`` behind a
                ``TRASHED_EXTERNAL_ID_PREFIX`` id. This happens in the same
                statement as the base record's write, so a write the graph
                refuses leaves them holding it, even where each statement
                commits on its own (Neo4j by default).
        """
        pass

    @abstractmethod
    async def create_record_relation(
        self,
        from_record_id: str,
        to_record_id: str,
        relation_type: str,
        transaction: str | None = None
    ) -> None:
        """
        Create a relation edge between two records.

        Args:
            from_record_id (str): Source record ID
            to_record_id (str): Target record ID
            relation_type (str): Type of relation (e.g., "PARENT_CHILD", "ATTACHMENT", "SIBLING", "BLOCKS", etc.)
            transaction (Optional[str]): Optional transaction ID
        """
        pass

    async def upsert_record_under_parent(
        self,
        record: "Record",
        parent_record_id: str | None,
        transaction: str | None = None,
    ) -> None:
        """Upsert a moved *record* and make *parent_record_id* its only PARENT_CHILD parent.

        None leaves it under no parent: the root of its knowledge base. A parent
        that is not in the graph, or is in the trash, raises ``MoveDestinationMissing``
        before anything is written: a folder deleted while the move was on its way
        would take the item out of its old folder and put it in none, and one moved
        to the trash would hide it there. Records in the trash holding
        the record's external id give it up, as in ``batch_upsert_records``.
        Concrete by design: a provider with real transactions keeps the separate
        calls. Neo4j overrides it with one statement: with the old edge deleted on
        its own, a move that failed afterwards left the item, and everything
        beneath it, in no folder at all.
        """
        if parent_record_id:
            parent = await self.get_document(
                parent_record_id, CollectionNames.RECORDS.value, transaction, raise_on_error=True
            )
            if not parent or not is_live_record(parent):
                raise MoveDestinationMissing(record.id, parent_record_id)
        await self.delete_parent_child_edge_to_record(record.id, transaction)
        await self.batch_upsert_records([record], transaction, release_trashed_external_ids=True)
        if parent_record_id:
            await self.create_record_relation(
                parent_record_id, record.id, RecordRelations.PARENT_CHILD.value, transaction
            )
            # Out of the KB root: a second hierarchy parent would list it twice.
            await self._delete_hierarchy_edge(
                record.connector_id, CollectionNames.APPS.value, record.id, transaction
            )
        else:
            # At the root it hangs off its knowledge base's App, or the hub cannot reach it.
            now = get_epoch_timestamp_in_ms()
            await self.batch_create_edges(
                [{
                    "from_id": record.connector_id,
                    "from_collection": CollectionNames.APPS.value,
                    "to_id": record.id,
                    "to_collection": CollectionNames.RECORDS.value,
                    "relationshipType": RecordRelations.PARENT_CHILD.value,
                    "createdAtTimestamp": now,
                    "updatedAtTimestamp": now,
                }],
                CollectionNames.NODE_RELATIONS.value,
                transaction,
            )

    @abstractmethod
    async def batch_upsert_record_groups(
        self,
        record_groups: list,
        transaction: str | None = None
    ) -> None:
        """
        Batch upsert record groups (folders/spaces/categories).

        Args:
            record_groups (List[RecordGroup]): List of RecordGroup objects
            transaction (Optional[Any]): Optional transaction context
        """
        pass

    @abstractmethod
    async def create_record_group_relation(
        self,
        record_id: str,
        record_group_id: str,
        transaction: str | None = None
    ) -> None:
        """
        Create BELONGS_TO edge from record to record group.

        Args:
            record_id (str): Record ID
            record_group_id (str): Record group ID
            transaction (Optional[Any]): Optional transaction context
        """
        pass

    @abstractmethod
    async def create_record_groups_relation(
        self,
        child_id: str,
        parent_id: str,
        transaction: str | None = None
    ) -> None:
        """
        Create BELONGS_TO edge from child record group to parent record group.

        Args:
            child_id (str): Child record group ID
            parent_id (str): Parent record group ID
            transaction (Optional[Any]): Optional transaction context
        """
        pass

    @abstractmethod
    async def create_inherit_permissions_relation_record_group(
        self,
        record_id: str,
        record_group_id: str,
        transaction: str | None = None
    ) -> None:
        """
        Create INHERIT_PERMISSIONS edge from record to record group.

        Args:
            record_id (str): Record ID
            record_group_id (str): Record group ID
            transaction (Optional[Any]): Optional transaction context
        """
        pass

    async def get_virtual_record_holders(
        self,
        virtual_record_ids: list[str],
        org_id: str,
        transaction: str | None = None,
    ) -> dict[str, list[dict]]:
        """Every record of ``org_id`` holding each of these VRIDs, trashed ones included.

        Deduplicated content is stored once, under whichever connector indexed
        it first; before that connector's storage is deleted its copy is handed
        over to one of these holders. A trashed holder counts: a restore needs
        the content, and the trash purge releases it later. VRIDs nobody holds
        are absent from the result. Each holder carries ``id``, ``connectorId``,
        ``connectorName``, ``recordGroupId``, ``recordName``, ``webUrl``,
        ``contentRev`` (None when unset) and ``isDeleted`` (a bool).

        Raises on failure rather than returning an empty mapping, which would
        read as "nothing is shared" and let the caller delete shared storage.
        """
        raise NotImplementedError

    @abstractmethod
    async def get_records_by_virtual_record_id(
        self,
        virtual_record_id: str,
        accessible_record_ids: list[str] | None = None,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[str]:
        """Keys of every live record sharing this virtualRecordId.

        The authority for vector deletion. A point may be removed only when
        this returns nothing: content is deduplicated, so one virtualRecordId
        can be reached through several records, and deleting on the strength of
        one of them disappearing would take the others' vectors with it.

        Two properties the callers depend on, and that any implementation must
        preserve:

        - **Not scoped by connector or org.** The question is "does anything at
          all still reference this content", so a record belonging to another
          connector must be returned. Narrowing it would make the delete path
          unsafe rather than stricter.
        - **Soft-deleted records excluded.** A tombstone answering "yes, still
          referenced" would strand its vectors permanently.

        ``accessible_record_ids`` narrows to a permission-filtered set for read
        paths; the delete path passes nothing and sees everything.

        ``visibility=DELETED`` asks the other question the orphan sweeper needs:
        does a record in the trash still hold this content for the purge?

        Args:
            virtual_record_id: The content identity to look up
            accessible_record_ids: Optional permission filter (read paths only)
            transaction: Optional transaction ID

        Returns:
            List[str]: Record keys, empty when nothing references it
        """
        raise NotImplementedError

    @abstractmethod
    async def get_virtual_record_ids_in_use(
        self,
        virtual_record_ids: list[str],
        *,
        visibility: RecordVisibility = RecordVisibility.LIVE,
        transaction: str | None = None,
    ) -> set[str]:
        """The subset of ``virtual_record_ids`` that at least one record holds.

        ``get_records_by_virtual_record_id`` answered for many VRIDs in one
        round trip, with the same predicate per VRID: not scoped by connector or
        org, and ``visibility`` choosing live or trashed records. A sweep over
        many VRIDs asks this instead of one query each.

        Raises on failure rather than answering an empty set, which would read
        as "nothing references these" and let the caller delete their vectors.
        """
        raise NotImplementedError

    @abstractmethod
    async def count_connector_records_by_status(
        self,
        connector_id: str,
        statuses: list[str],
        *,
        transaction: str | None = None,
    ) -> dict[str, int]:
        """Live records of this connector per indexing status, for ``statuses`` only.

        The cheap counterpart of :meth:`get_connector_stats`, polled by
        connector cards: a seek on the (connectorId, indexingStatus) index
        prefix, no walk from the App. Placeholders, internal records and
        folders are left out as the stats leave them out. Raises on failure.
        """
        raise NotImplementedError

    @abstractmethod
    async def count_records_indexed_since(
        self,
        connector_id: str,
        since_ms: int,
        *,
        transaction: str | None = None,
    ) -> tuple[int, int | None]:
        """How many of this connector's records the indexing pipeline finished with after ``since_ms``, and the
        finish time of the first of them (``None`` when none did).

        The indexing speed behind the progress estimate. The first finish time
        lets the caller measure that speed over the time records were actually
        finishing: over the whole window it reads many times too slow right
        after indexing starts. It counts a record in
        any status of ``INDEXING_SETTLED_STATUSES`` whose ``lastIndexTimestamp``
        is after ``since_ms``: the pipeline stamps that field when it ends a
        record, indexed or empty alike. A record set aside before the pipeline
        (an unsupported type, a password-protected file, one over the size
        limit) is given no stamp and is not counted, so on a source with many
        of those the backlog drains faster than this count says and the
        estimate reads long. FAILED is left out: a failure may be taken up
        again, and counting it would promise an earlier finish. Raises on
        failure.
        """
        raise NotImplementedError

    @abstractmethod
    async def has_records_indexed_since(
        self,
        connector_id: str,
        since_ms: int,
        *,
        transaction: str | None = None,
    ) -> bool:
        """Whether a record of this connector finished indexing after ``since_ms``.

        Asked when a record has waited a day on its source's rate limit. If the
        connector's other records were indexed meanwhile, the source is serving
        the connector and the record is only waiting its turn in a backlog.
        Looks for one COMPLETED record with a ``lastIndexTimestamp`` after
        ``since_ms`` and stops at the first.

        Raises on failure; the caller decides what an unknown answer means.
        """
        raise NotImplementedError

    @abstractmethod
    async def get_accessible_connector_types(
        self,
        user_id: str,
        org_id: str,
    ) -> list[str]:
        """Distinct connector *types* this user can reach, as ``Connectors`` values.

        The type ("DRIVE", "SLACK", "KB"), not the instance id — two Google
        Drive connections yield one entry. Used by the query path to narrow a
        multi-collection search to the collections the user could match in at
        all, instead of fanning out across every one the deployment manages.

        Purely an optimization, and callers must stay correct without it: an
        empty list means "could not narrow", never "this user can reach
        nothing". Permission enforcement stays with
        ``get_accessible_virtual_record_ids``, which gates the actual results —
        this only decides where to look.

        Args:
            user_id (str): The userId field value in the users collection
            org_id (str): The organization to scope the lookup to

        Returns:
            List[str]: Distinct connector type values, in no particular order
        """
        raise NotImplementedError

    @abstractmethod
    async def records_accept_indexed_copy(self) -> bool:
        """Whether record writes that carry ``hasIndexedCopy`` will be accepted.

        A store that validates record documents refuses the field until its
        schema allows it, and then refuses every finished-indexing write.
        """
        raise NotImplementedError

    @abstractmethod
    async def backfill_indexed_copy_flags(self, batch_size: int = 10_000) -> int:
        """Mark every COMPLETED record that predates ``hasIndexedCopy`` as having one.

        Idempotent and batched; returns how many records it marked.
        """
        raise NotImplementedError

    @abstractmethod
    async def get_accessible_virtual_record_ids(
        self,
        user_id: str,
        org_id: str,
        filters: dict[str, list[str]] | None = None,
        time_range: dict[str, int] | None = None,
        *,
        raise_on_error: bool = False,
        exclude_app_ids: frozenset[str] = frozenset(),
        virtual_record_ids: Iterable[str] | None = None,
    ) -> dict[str, str]:
        """
        Get a mapping of virtualRecordId -> recordId for all records accessible to a user.

        Each virtualRecordId maps to the specific recordId (the record's key/id) that the user
        has permission to access. This prevents cross-connector leakage where multiple connectors
        share the same virtualRecordId but only one is accessible to the user.
        When several accessible records carry one virtualRecordId, the smallest record id is the one
        returned (the rule ``check_access`` states), whatever grant or app reached it: readers with the
        same access are given the same record.
        With ``virtual_record_ids``, only those virtual record ids are read: the answer equals the whole map cut
        to them (the same filters, dates, exclusions and smallest record id, by the same strategy the whole read
        takes), and the work starts from their records instead of from everything the user can reach. A cached
        whole map may answer it, cut to the ids (the staleness the whole read accepts); a pinned read never
        writes the cache, as its part of a map is not the whole. An empty set answers ``{}`` with no read.

        Args:
            user_id (str): The userId field value in users collection
            org_id (str): The org_id to filter anyone collection
            filters (Optional[Dict[str, List[str]]]): Optional filters for departments, categories, languages, topics etc.
                Format: {
                    'departments': [dept_ids],
                    'categories': [cat_ids],
                    'subcategories1': [subcat1_ids],
                    'subcategories2': [subcat2_ids],
                    'subcategories3': [subcat3_ids],
                    'languages': [language_ids],
                    'topics': [topic_ids],
                    'kb': [kb_ids],
                    'apps': [connector_ids]
                }
            time_range (Optional[Dict[str, int]]): Optional source-creation time bounds in epoch ms.
                Keys: 'source_created_after_ms' (inclusive lower), 'source_created_before_ms' (inclusive upper).
                Filters on record.sourceCreatedAtTimestamp.
            raise_on_error: raise when any part of the permission read fails,
                instead of leaving that part out. Without it, a failed read and a
                user who can reach nothing both return {}.
            exclude_app_ids: apps (connectors and Collections) to leave out even where the user has access,
                e.g. the Acme Corp demo for someone who switched it off. An excluded app contributes no mapping,
                even when ``filters`` names it.

        Returns:
            Dict[str, str]: Mapping of virtualRecordId -> recordId
        """
        pass

    @abstractmethod
    async def get_accessible_virtual_record_copies(
        self,
        user_id: str,
        org_id: str,
        filters: dict[str, list[str]] | None = None,
        time_range: dict[str, int] | None = None,
        *,
        exclude_app_ids: frozenset[str] = frozenset(),
    ) -> dict[str, tuple[str, ...]]:
        """``get_accessible_virtual_record_ids`` with every record kept: ``{virtualRecordId: (recordId, ...)}``, the
        ids sorted, of each record that passes the whole enumeration (apps and selection, metadata filters, the
        demo-app exclusion, dates, indexed, live and not internal). Several records can share a virtual record
        id; the one-record map keeps the smallest record id among them, whoever can open it. This
        one does not choose: a search under people checks each record and lets the smallest readable one
        decide. Never cached; raises on any failure (an incomplete list would read as fewer records)."""
        pass

    async def get_accessible_containers(
        self,
        user_id: str,
        org_id: str,
        filters: dict[str, list[str]] | None = None,
        time_range: dict[str, int] | None = None,
    ) -> AccessibleContainers:
        """The containers a user may search, as an alternative to enumerating records.

        Bounded by how many connectors and record groups a user reaches rather
        than how many records, which is the point: the id list this replaces
        grows with the corpus and is already past OpenSearch's default
        ``index.max_terms_count`` on large tenants.

        Concrete rather than abstract because the safe answer here is not the
        empty one. An all-empty result with no ``fallback_reason`` reads
        as "this user can search nothing" — a silent, total outage for any
        provider that had simply not implemented it. Encoding the fallback once
        is the value; a provider that overrides this opts in, and one that does
        not keeps today's behaviour. Same reasoning as
        ``get_node_relations_batch``.

        ``apps`` and ``kb`` scope the result: an implementation must narrow
        every set to ``requested_scope_ids(filters)`` and echo that scope in
        ``scope_connector_ids``. Any other filter key or a ``time_range`` must
        return a ``fallback_reason`` rather than silently dropping the
        narrowing — see ``_unsupported_container_filters``.

        Returns:
            AccessibleContainers. Check ``usable`` before building a filter from
            it; ``fallback_reason`` says why not when it is False.
        """
        return AccessibleContainers(
            fallback_reason="provider does not implement container filtering"
        )

    def permission_hierarchy_view(self) -> "HierarchyView":
        """The organisation's record groups and scopes, for `app.services.permissions.ViewerScopeResolver`.

        Concrete and failing, like ``check_access``: a backend without it must be refused loudly, never read as
        "no scopes"."""
        raise NotImplementedError(f"{type(self).__name__} has no permission hierarchy view")

    async def store_time(self) -> float:
        """The store's own clock, in epoch seconds. Leases that a writer and a sweeper judge are written and read by this clock, so a host whose
        clock is off cannot make a live lease look dead. A provider that cannot say raises, and so does a read slower than
        ``STORE_CLOCK_TIMEOUT_SECONDS`` as far as the callers are concerned: a writer then writes its lease by the local clock and marks it unknown,
        a sweep recovers nothing that round, and the operator view reports the unknown clock. Nothing is recovered by the local clock."""
        raise NotImplementedError(f"{type(self).__name__} has no store clock")

    async def increment_node_field(
        self, key: str, collection: str, field: str, transaction: str | None = None
    ) -> int | None:
        """Add one to a numeric field of a node in one statement, under the node's write lock, and return the new value (None when the
        node does not exist). Never read-then-write: two transactions that both increment get two different values. The default is a
        read and a write; the graph providers override it."""
        node = await self.get_document(key, collection, transaction=transaction, raise_on_error=True)
        if node is None:
            return None
        value = int(node.get(field) or 0) + 1
        if not await self.update_node(key, collection, {field: value}, transaction):
            return None  # the node went away between the read and the write
        return value

    async def get_structure_of_nodes(
        self, collection: str, node_ids: list[str], transaction: str | None = None, *, raise_on_error: bool = False
    ) -> dict[str, frozenset]:
        """For each node of ``collection``, the hierarchy (PARENT_CHILD, ATTACHMENT), group (BELONGS_TO) and inherit edges that decide
        its access, as hashable tuples, and whether it has any grant (a PERMISSION edge into it; which grants, never). Read inside ``transaction`` when given. This default asks edge by edge; the
        graph providers override it with one query for all the nodes."""
        out: dict[str, frozenset] = {}
        for node_id in node_ids:
            me = f"{collection}/{node_id}"
            edges: set[tuple] = set()
            for edge_collection in (CollectionNames.BELONGS_TO.value, CollectionNames.INHERIT_PERMISSIONS.value):
                for e in await self.get_edges_from_node(me, edge_collection, transaction=transaction, raise_on_error=raise_on_error) or []:
                    edges.add((edge_collection, e.get("_from"), e.get("_to")))
            for e in await self.get_edges_to_node(me, CollectionNames.NODE_RELATIONS.value, transaction=transaction, raise_on_error=raise_on_error) or []:
                if e.get("relationshipType") in ("PARENT_CHILD", "ATTACHMENT"):
                    edges.add((CollectionNames.NODE_RELATIONS.value, e.get("_from"), e.get("_to"), e.get("relationshipType")))
            if await self.get_edges_to_node(me, CollectionNames.PERMISSION.value, transaction=transaction, raise_on_error=raise_on_error):
                edges.add(("granted", node_id))
            out[node_id] = frozenset(edges)
        return out

    def permission_stamp_graph(self) -> "StampGraph":
        """What a scope-field stamper reads about records and record groups, for `app.services.permissions.ScopeProjector`.

        Concrete and failing, like ``permission_hierarchy_view``: a backend without it must be refused loudly, never read
        as "every record is its container"."""
        raise NotImplementedError(f"{type(self).__name__} has no permission stamp graph")

    def explain_graph(self) -> "StampGraph":
        """What `app.services.permissions.explain` reads to say why somebody can or cannot open a record: `app` and `nodes` only. A store
        that serves no stamps (``permission_stamp_graph`` refused) may still answer it."""
        return self.permission_stamp_graph()

    @abstractmethod
    async def get_entity_access_context(
        self,
        user_id: str,
        org_id: str,
        source_ids: list[str] | None = None,
        transaction: str | None = None,
        exclude_app_ids: frozenset[str] = frozenset(),
    ) -> dict[str, Any] | None:
        """
        The apps and record groups a user can reach, for permission-scoping
        knowledge-graph entity search (``app.modules.retrieval.entity_permissions``).

        Apps:
          - Apps linked by ``userAppRelation``, directly or via a team the
            user belongs to (same paths as ``get_user_apps``).
          - KB apps (``type == "KB"``, ``orgId == org_id``) shared through a
            ``permission`` edge, directly (``type USER``) or via a team
            (``type TEAM``) — KB sharing never creates a ``userAppRelation``.
          - The connector of each ``authenticatedAs`` link (a source account
            the user authenticated that connector as).
          - Narrowed to ``source_ids`` when it is non-empty.
          - Minus ``exclude_app_ids``, even when named in ``source_ids``; their
            record groups drop out with them.

        Record groups (only for apps that are neither KB nor
        ``permissionModel == APP_LEVEL``):
          - Seeded by the Knowledge Hub RecordGroup paths: direct USER
            permission, group/role (GROUP/ROLE edge), org (ORG edge via the
            user's ORGANIZATION ``belongsTo``), and team (TEAM edge). The
            USER, group/role and team paths also run from each linked source
            account, for record groups of that link's connector only.
          - Plus child record groups inheriting from a seed via
            ``inheritPermissions`` (depth 1..``CONTAINER_INHERIT_MAX_DEPTH``,
            through record groups only), skipping seeds with ``hideChildren``.
          - Every group filtered by ``orgId == org_id``, not deleted, and
            ``connectorId`` in the qualifying apps above.

        Args:
            user_id: The ``userId`` field of the user document.
            org_id: Organization to scope apps and record groups to.
            source_ids: Optional app/KB ids to narrow the result to.
            transaction: Optional transaction id.
            exclude_app_ids: Apps to leave out even where the user has access,
                e.g. a demo connector the user switched off.

        Returns:
            ``None`` when the user does not exist, otherwise::

                {
                  "user_key": str,
                  "apps": [{"id", "name", "type", "permissionModel"}],
                  "record_group_ids": [str],
                }

            Two keys are optional, for a store that cannot list all that a
            user reaches; no store returns them yet. With them a count says
            "at least" where it would otherwise call itself exact, and a
            list or a lookup says that it may be missing some, whether or
            not it found any.

            - ``apps_by_record``: apps of which the user may open some
              records, where the store cannot say which without asking
              about each. Narrowed by ``source_ids`` and
              ``exclude_app_ids`` as ``apps`` is, and in no other list
              here. One without a ``name`` is not listed by name.
            - ``left_out`` (True): the user may be able to open something
              that no list here reaches.

            A store that returns them answers for this:

            1. ``check_access`` decides every record and every container
               of such an app, under the limits it is given (``scopes``).
            2. The grants it is given for that
               (``get_knowledge_hub_access_v3``) cover these apps.
            3. ``get_record_query_candidates`` finds all records of such an
               app by the app's id.
            4. With ``left_out``, ``check_access`` may refuse what the lists
               do not reach. Nothing is then said to be none or all: each
               count says that something was left out.

        Raises:
            Exception: on any query failure. Callers fail closed and report
                the failure instead of treating it as "no access".
        """
        pass

    @abstractmethod
    async def get_records_by_record_ids(
        self,
        record_ids: list[str],
        org_id: str,
        visibility: RecordVisibility = RecordVisibility.LIVE,
        *,
        raise_on_error: bool = False,
        fields: Sequence[str] | None = None,
        timeout: float | None = None,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Batch fetch full record documents by their record IDs (_key in Arango / id in Neo4j).

        A failed query answers an empty list, or raises with ``raise_on_error``: a caller that
        acts on "none of these records is there" must not read a failure as that answer.

        With ``fields``, each document holds only those fields and its key (``RECORD_KEY_FIELDS``, as the
        store spells it): the full document restricted to them, a field the record lacks still absent. The
        records returned are the same as without it. A name that is not a plain identifier raises ValueError, also
        with no ids. ``timeout`` (seconds) bounds the statement on the store; None keeps the store's own limit.

        This is used after Qdrant search to fetch the specific permission-verified records
        using the recordIds from the accessible virtual ID map, preventing cross-connector
        leakage.

        Args:
            record_ids: List of record key/id values to fetch
            org_id: Organization ID for additional filtering
            visibility: ``LIVE`` (default) leaves out records in the trash,
                ``DELETED`` returns only those, ``ALL`` returns both.
            transaction: Read inside this transaction.

        Returns:
            List[Dict[str, Any]]: List of full record dictionaries
        """
        pass

    @abstractmethod
    async def batch_upsert_record_permissions(
        self,
        record_id: str,
        permissions: list[dict],
        transaction: str | None = None
    ) -> None:
        """
        Batch upsert permissions for a record.

        Args:
            record_id (str): Record ID
            permissions (List[Dict]): List of permission data
            transaction (Optional[Any]): Optional transaction context
        """
        pass

    @abstractmethod
    async def get_first_user_with_permission_to_node(
        self,
        node_id: str,
        node_collection: str,
        transaction: str | None = None
    ) -> Optional['User']:
        """
        Get the first user with permission to a node.

        Args:
            node_id (str): Node ID
            node_collection (str): Node collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[User]: User object if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_users_with_permission_to_node(
        self,
        node_id: str,
        node_collection: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list['User']:
        """
        Get all users with permission to a node.

        Args:
            node_id (str): Node ID
            node_collection (str): Node collection name
            transaction (Optional[Any]): Optional transaction context
            raise_on_error: Raise when the read fails, instead of answering an
                empty list that reads as "nobody has access"

        Returns:
            List[User]: List of user objects
        """
        pass

    @abstractmethod
    async def get_groups_with_permission_to_node(
        self,
        node_id: str,
        node_collection: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list['AppUserGroup']:
        """
        Get the user groups holding a direct permission edge to a node.

        Args:
            node_id (str): Node ID
            node_collection (str): Node collection name
            transaction (Optional[Any]): Optional transaction context
            raise_on_error: Raise when the read fails, instead of answering an
                empty list that reads as "no group has access"

        Returns:
            List[AppUserGroup]: The groups with a permission edge to the node
        """
        pass

    @abstractmethod
    async def check_record_access_with_details(
        self,
        user_id: str,
        org_id: str,
        record_id: str,
    ) -> dict | None:
        """
        Check record access and return record details if accessible.

        Args:
            user_id: The userId field value in users collection
            org_id: The organization ID
            record_id: The record ID to check access for

        Returns:
            Dict with record, knowledgeBase, folder, metadata, permissions if accessible;
            None if not, and always None for a record in the trash. Any failure to read
            the graph raises: a read that failed is never None.
        """
        pass

    @abstractmethod
    async def get_record_owner_source_user_email(
        self,
        record_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> str | None:
        """
        Get the owner's source email for a record.

        Args:
            record_id (str): Record ID
            transaction (Optional[Any]): Optional transaction context
            raise_on_error (bool): Propagate a failed read instead of answering
                None, which a caller would take for "no owner"

        Returns:
            Optional[str]: Owner email if found, None otherwise
        """
        pass

    # ==================== File/Parent Operations ====================

    # ==================== Sync Point Operations ====================

    @abstractmethod
    async def get_sync_point(
        self,
        key: str,
        collection: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> dict | None:
        """
        Get a sync point by key.

        Args:
            key (str): Sync point key
            collection (str): Collection name
            transaction (Optional[Any]): Optional transaction context
            raise_on_error: Propagate the failure instead of answering None.

        Returns:
            Optional[Dict]: Sync point data if found, None otherwise
        """
        pass

    @abstractmethod
    async def list_sync_points(
        self,
        org_id: str,
        collection: str,
        *,
        after_key: str | None = None,
        limit: int = 500,
    ) -> list[dict]:
        """One org's sync points in ``syncPointKey`` order, those after ``after_key`` (a keyset page: a point written
        or removed meanwhile never shifts another out of the walk). For a sweep over every sync point, such as the
        ``SECRET_KEY`` rotation's (WP87-FU-4b); a page shorter than ``limit`` is the last."""
        pass

    @abstractmethod
    async def upsert_sync_point(
        self,
        sync_point_key: str,
        sync_point_data: dict,
        collection: str,
        transaction: str | None = None
    ) -> bool:
        """
        Upsert a sync point.

        Fields merge into the stored point. A field given as None is removed, so it reads back absent on
        every store (not stored as null).

        Args:
            sync_point_key (str): Sync point key
            sync_point_data (Dict): Sync point data
            collection (str): Collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            bool: True if successful, False otherwise
        """
        pass

    @abstractmethod
    async def backfill_block_name_folded(self, limit: int = 5000) -> int:
        """Set ``nameFolded`` (lower-cased ``name``) on up to ``limit`` code blocks lacking it.

        Returns how many were updated; 0 means none is left.
        """
        pass

    @abstractmethod
    async def backfill_code_path_scope(self, limit: int = 5000, *, org_id: str | None = None, cursor: ScopeCursor | None = None) -> int:
        """Copy ``connectorId`` and ``recordGroupId`` from each code file's record onto up to ``limit`` ``codeFiles`` lacking ``connectorId``
        (one whose record has a connector), and set ``repoKey`` (``entities.repo_key`` of ``groupName``) on record groups lacking it.
        With ``org_id``, only that org's rows (under an org context it must be the bound org). Without it, every org's under a system context;
        on PostgreSQL under an org context, only the bound org's.

        Returns how many rows this batch updated. 0 does not mean none is left (a writer may have filled the rows the batch picked): ask
        ``code_path_scope_pending``. Idempotent, and safe beside writers: a row a writer gave the fields is not touched.

        With a ``cursor``, a batch examines the next ``limit`` code files lacking ``connectorId`` past it in key order, moves the cursor, and sets
        ``exhausted`` when the code files are all walked (the record groups are then filled, ``limit`` at a time, as without one). A batch may
        update 0 rows while the walk goes on: stop on ``exhausted``, not on a count. ``exhausted`` ends only the code-file walk; the record groups are
        filled ``limit`` at a time, so keep calling, and stop only when ``code_path_scope_pending`` is false.
        """
        pass

    @abstractmethod
    async def code_path_scope_pending(self, *, org_id: str | None = None) -> bool:
        """Whether any row ``backfill_code_path_scope`` would fill remains, in the same orgs it would fill for that ``org_id``: a code file lacking
        ``connectorId`` whose record has one, or a record group with a ``groupName`` and no ``repoKey``. Read directly, so the backfill is done only when this says so, whatever one batch updated."""
        pass

    @abstractmethod
    async def update_sync_point_if(
        self,
        sync_point_key: str,
        expected: dict[str, Any],
        sync_point_data: dict,
        collection: str,
    ) -> bool:
        """Update an existing sync point only if every ``expected`` field still holds its value.

        A compare-and-set: ``None`` matches a missing or null field, and a None in
        ``sync_point_data`` removes that field, as in ``upsert_sync_point``. Returns
        whether the update was applied; False when the sync point is missing
        or any expected field has changed since the caller read it.
        """
        pass

    async def create_sync_point_if_absent(self, sync_point_key: str, sync_point_data: dict, collection: str) -> bool:
        """Create the sync point only when none exists for ``sync_point_key``; True when this call created it.

        Atomic: of any number of concurrent callers on a missing point, exactly one gets True. Used where the first writer must be
        the only one, such as the first claim of a build counter. Stores that cannot give that guarantee raise.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot create a sync point if absent")

    @abstractmethod
    async def remove_sync_point(
        self,
        key: str,
        collection: str,
        transaction: str | None = None
    ) -> None:
        """
        Remove sync point by syncPointKey field.

        Args:
            key (str): Sync point key
            collection (str): Collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            bool: True if successful, False otherwise
        """
        pass

    @abstractmethod
    async def delete_sync_points_by_connector_id(
        self,
        connector_id: str,
        transaction: str | None = None
    ) -> tuple[int, bool]:
        """
        Delete the sync points of a given connector, as a full sync's preparation does. A sync point stored with
        ``keepOnFullSync: true`` is kept: it holds state a full sync must carry over (deleting the connector removes
        it with the rest, by its connectorId).

        Args:
            connector_id (str): The connector ID to delete sync points for
            transaction (Optional[str]): Optional transaction context

        Returns:
            Tuple[int, bool]: Tuple of (deleted_count, success_flag)
        """
        pass

    @abstractmethod
    async def delete_connector_sync_edges(
        self,
        connector_id: str,
        transaction: str | None = None
    ) -> tuple[int, bool]:
        """
        Delete only sync-created edges for a connector (belongsTo, nodeRelations,
        permission, inheritPermissions, userAppRelation). Does not delete nodes or
        isOfType/indexing data.

        A full sync no longer calls this before it starts: a sync cut off partway
        left every node it had not reached yet unlinked. It removes what it did
        not see after it finishes instead (``unlink_nodes_missed_by_full_sync``).

        Args:
            connector_id: The connector ID (app _key).
            transaction: Optional transaction context.

        Returns:
            Tuple of (total_deleted_edges_count, success_flag).
        """
        pass

    async def unlink_nodes_missed_by_full_sync(
        self,
        connector_id: str,
        seen: Mapping[str, Collection[str]],
        *,
        window_start_ms: int | None = None,
        windowed_group_types: Collection[str] = (),
        transaction: str | None = None,
    ) -> tuple[int, bool]:
        """
        After a full sync ran to the end, remove the sync edges of the connector's
        records, record groups, groups and roles that it did not see.

        Call this only for a full sync that finished: one cut off partway saw only
        part of the source, and must unlink nothing.

        Args:
            connector_id: The connector ID (app _key).
            seen: Per collection (records, recordGroups, groups, roles), the keys
                of the nodes the sync wrote. A node not listed is unseen.
            window_start_ms: When set, the sync read only items created at or
                after this time. An unseen record created before it, an unseen
                group of a type in ``windowed_group_types`` created before it, and
                the unseen records in such a group keep their links: they were
                not read, not deleted. They lose only their permission edges,
                which the sync could not check.
            windowed_group_types: Record group types the window applies to.
            transaction: Optional transaction context.

        Returns:
            Tuple of (deleted_edges_count, success_flag). A failure answers
            ``(0, False)``; inside a caller's transaction the transaction may
            then be aborted, so the caller rolls back. A missing org raises.

        Not abstract: the rule lives in ``common/full_sync_unlink.py`` on ``delete_edges_of_nodes``.
        """
        from app.services.graph_db.common.full_sync_unlink import unlink_missed

        return await unlink_missed(
            self, connector_id, seen, window_start_ms=window_start_ms, windowed_group_types=windowed_group_types,
            transaction=transaction,
        )

    async def plan_nodes_missed_by_full_sync(
        self,
        connector_id: str,
        seen: Mapping[str, Collection[str]],
        *,
        window_start_ms: int | None = None,
        windowed_group_types: Collection[str] = (),
        transaction: str | None = None,
    ) -> "FullSyncRemovalPlan":
        """What ``unlink_nodes_missed_by_full_sync`` would unlink, split the same way, plus the number of the
        connector's records not in the trash. Read only; a failed read raises, so a partial read never plans a delete.

        Not abstract: ``common/full_sync_unlink.py`` on ``collect_connector_entities`` and ``get_nodes_by_field_in``."""
        from app.services.graph_db.common.full_sync_unlink import (
            plan_missed,
            removal_plan,
        )

        return removal_plan(*await plan_missed(
            self, connector_id, seen, window_start_ms, windowed_group_types, transaction, count_live=True,
        ))

    async def get_unseen_records_to_keep(
        self,
        connector_id: str,
        record_ids: list[str],
        unseen: Collection[str],
        transaction: str | None = None,
    ) -> set[str]:
        """Among ``record_ids`` (records a full sync did not see), the ones it must not delete: those in the trash,
        uploads, and the PARENT_CHILD / ATTACHMENT parent of a record not in ``unseen`` (a seen child still needs it).
        Only the connector's records in its org are looked at. A failed read raises.

        Not abstract: the rule lives in ``common/full_sync_unlink.py`` on the generic primitives."""
        from app.services.graph_db.common.full_sync_unlink import unseen_records_to_keep

        return await unseen_records_to_keep(self, connector_id, record_ids, unseen, transaction)

    # ==================== Batch/Bulk Operations ====================

    @contextlib.asynccontextmanager
    async def user_email_unit(self, org_id: str, email: str) -> AsyncIterator[str | None]:
        """A transaction in which a user of ``email`` in the org is looked up and written without racing a connector's user write.
        Only Neo4j takes one (an address lock); the others run without a transaction, as before."""
        yield None

    @abstractmethod
    async def batch_upsert_app_users(
        self,
        users: list,
        transaction: str | None = None,
        *,
        org_id: str,
    ) -> None:
        """
        Batch upsert app users with org and app relations.

        Creates users if they don't exist, creates org relation and user-app relation. The users are looked up and
        created in ``org_id``, the connector's org: a user belongs to the org whose connector lists it.

        Args:
            users (List[AppUser]): List of AppUser objects
            transaction (Optional[Any]): Optional transaction context
            org_id (str): The org of the connector the users come from
        """
        pass

    @abstractmethod
    async def ensure_team_app_edge(
        self,
        connector_id: str,
        org_id: str,
        transaction: Optional[str] = None
    ) -> None:
        """
        Ensure the org's "All" team has an edge to the app in userAppRelation.
        Idempotent: creates teams/all_{org_id} -> apps/{connector_id} if not present.
        Used by TEAM-scope connectors so all org members get app access via the team.

        The All team and user PERMISSION edges are created by migration and user-added
        events (see ensure_all_team_with_users); this method only creates the team->app edge.
        """
        pass

    # ==================== Authenticated-as (creator -> source account) ====================

    @abstractmethod
    async def upsert_authenticated_as(
        self,
        creator_key: str,
        source_user_key: str,
        connector_id: str,
        org_id: str,
        transaction: str | None = None,
        *,
        target_collection: str = "users",
    ) -> None:
        """
        Link a connector creator to the source account the connector is authenticated as: a ``users`` node, or a
        ``sourceAccounts`` node when the connector keeps its accounts in the graph (``target_collection``).

        Exactly one such link exists per connector instance: re-linking repoints it. The directory links of the
        connector (``via``: ``directory``) are not this link and are left alone, here and in ``remove_authenticated_as``.
        """
        pass

    @abstractmethod
    async def set_directory_link(
        self,
        user_key: str,
        connector_id: str,
        email: str,
        org_id: str,
        transaction: str | None = None,
    ) -> None:
        """
        The user's only directory link (``via``: ``directory``) in the connector goes to the one account of the connector whose address is
        ``email`` and that is not withdrawn; with none or several, or when the user is deactivated (``isActive`` false; a missing field is a
        live user), the user has none. The accounts and the user are locked before they are read, so a concurrent withdrawal or delete is
        seen, whoever chose the address. Only directory links are read, written or removed: an authenticator link of the same pair, or a
        link without ``via``, is another edge and stays.
        """
        pass

    @abstractmethod
    async def remove_authenticated_as(
        self,
        connector_id: str,
        transaction: str | None = None,
    ) -> bool:
        """Remove the authenticated-as link for a connector instance (not its directory links). True if one existed."""
        pass

    async def remove_listed_authenticator_links(self, app_types: list[str]) -> tuple[list[dict], list[str]]:
        """Remove, in every org, the authenticated-as link of each connector instance whose app type is in
        ``app_types`` and whose link is wrong: the user it hangs off is listed by the connector as one of the source's own users
        (a source-user relation to the app with a source id, not an external collaborator), or the link points at that user
        itself. A link of a user the connector does not list stays. Needs a system context. Answers the links removed,
        ``{"connectorId", "org", "user", "selfLink"}`` each (``user``: the key of the user the link hung off; ``selfLink``: it
        pointed at that user, which does not show the source lists them), and the ids of the orgs whose removal failed (the links removed in the other orgs stay
        removed, so the caller still drops their caches).

        A store whose reads are not bound to an org makes one pass over the link collection, so the cost grows with the number
        of links and not with orgs times apps; a store whose statements are bound to one org makes one statement per org.
        """
        raise NotImplementedError

    @abstractmethod
    async def ensure_all_team_with_users(self, org_id: str) -> None:
        """
        Ensure the org's 'All' team exists and every active org user has a PERMISSION edge.

        Creates team node with id=all_{org_id} if missing, fetches all active users,
        and adds PERMISSION edges for users not already in the team.
        Oldest user (by createdAtTimestamp) gets OWNER; subsequent users get READER.

        Idempotent, runs without transaction, safe to call multiple times.

        Args:
            org_id: Organization ID
        """
        pass

    @abstractmethod
    async def add_user_to_all_team(self, org_id: str, user_key: str) -> None:
        """
        Add a specific user to the org's 'All' team with a PERMISSION edge.

        Ensures All team exists, checks if user already has PERMISSION edge,
        and adds it if missing. First user in team gets OWNER, subsequent get READER.

        Idempotent, safe to call multiple times for same user.

        Args:
            org_id: Organization ID
            user_key: User node ID (graph key)
        """
        pass

    @abstractmethod
    async def batch_upsert_user_groups(
        self,
        user_groups: list,
        transaction: str | None = None
    ) -> None:
        """
        Batch upsert user groups.

        Args:
            user_groups (List[AppUserGroup]): List of AppUserGroup objects
            transaction (Optional[Any]): Optional transaction context
        """
        pass

    @abstractmethod
    async def batch_upsert_app_roles(
        self,
        app_roles: list,
        transaction: str | None = None
    ) -> None:
        """
        Batch upsert app roles.

        Args:
            app_roles (List[AppRole]): List of AppRole objects
            transaction (Optional[Any]): Optional transaction context
        """
        pass

    @abstractmethod
    async def batch_upsert_orgs(
        self,
        orgs: list[dict],
        transaction: str | None = None
    ) -> None:
        """
        Batch upsert organizations.

        Args:
            orgs (List[Dict]): List of organization data
            transaction (Optional[Any]): Optional transaction context
        """
        pass

    @abstractmethod
    async def batch_create_user_app_edges(
        self,
        edges: list[dict]
    ) -> int:
        """
        Batch create user-app relationship edges.

        Args:
            edges (List[Dict]): List of edge data

        Returns:
            int: Number of edges created
        """
        pass

    @abstractmethod
    async def batch_create_entity_relations(
        self,
        edges: list[dict],
        transaction: Optional[str] = None
    ) -> int:
        """
        Batch create entity relation edges.

        A person-role edge also adds its record's type and role to the
        connector's set that ``get_role_carriers`` reads. The pair is noted
        before the edge is written, in ``transaction`` where it can write the
        connector, otherwise on its own before the call returns: a rollback or
        a stop in between can leave an extra pair but never an edge whose pair
        is missing. Noting only adds the pair it was given, so concurrent writers
        of one connector never lose each other's pairs. Where the store would
        write an edge for a record it cannot read (ArangoDB), such a
        person-role edge fails the call (``GraphWriteError``) before any edge
        of the batch is written, since its pair could not be noted.

        Args:
            edges (List[Dict]): List of edge data
            transaction (Optional[str]): Optional transaction context
        Returns:
            int: Number of edges created
        """
        pass
    # ==================== Entity ID Operations ====================

    @abstractmethod
    async def get_entity_id_by_email(
        self,
        email: str,
        transaction: str | None = None,
        *,
        org_id: str,
    ) -> str | None:
        """
        Get the ID of the user, group or person of org ``org_id`` with this email. The org is required: an address
        is unique only within an org.

        Args:
            email (str): Email address
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[str]: Entity ID if found, None otherwise
        """
        pass

    @abstractmethod
    async def bulk_get_entity_ids_by_email(
        self,
        emails: list[str],
        transaction: str | None = None,
        *,
        org_id: str,
    ) -> dict[str, tuple[str, str, str]]:
        """
        Bulk get entity IDs of org ``org_id`` for multiple emails (the org is required, as for get_entity_id_by_email).

        Args:
            emails (List[str]): List of email addresses
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Dict[str, Tuple[str, str, str]]: Map of email to (entity_id, collection, type)
        """
        pass

    # ==================== Connector-Specific Operations ====================

    @abstractmethod
    async def delete_records_and_relations(
        self,
        record_key: str,
        *,
        hard_delete: bool = False,
        transaction: str | None = None,
    ) -> bool:
        """
        Delete a record and all its relations. False when there was no such record.
        A raw primitive: children are not re-pointed and no delete event is published.

        Args:
            record_key (str): Record key to delete
            hard_delete (bool): Whether to permanently delete or mark as deleted
            transaction (Optional[Any]): Optional transaction context
        """
        pass

    @abstractmethod
    async def delete_record(
        self,
        record_id: str,
        user_id: str,
        org_id: str,
        transaction: str | None = None,
        *,
        soft_delete: bool = False,
        delete_source: DeleteSource = DeleteSource.USER,
    ) -> dict:
        """
        Main entry point for record deletion - routes to connector-specific methods.

        Args:
            record_id (str): Record ID to delete
            user_id (str): User ID performing the deletion
            org_id (str): Caller's organization; records outside it are reported as not found
            transaction (Optional[str]): Optional transaction context
            soft_delete (bool): After the same permission checks, move to the trash
                (``soft_delete_records``) exactly what the hard delete would remove,
                instead of removing it. The caller publishes the vectors-only
                cleanup from the result's ``virtualRecordIds``.
            delete_source (DeleteSource): Who the soft delete is recorded as.
                USER names ``user_id`` as the deleter; CONNECTOR (a sync delete)
                names no one.

        Returns:
            Dict: Result with success status and reason
        """
        pass

    @abstractmethod
    async def delete_record_by_external_id(
        self,
        connector_id: str,
        external_id: str,
        user_id: str,
        transaction: str | None = None,
        *,
        soft_delete: bool = False,
    ) -> dict | None:
        """
        Delete a record by external ID.

        Args:
            connector_id (str): Connector ID
            external_id (str): External record ID
            user_id (str): User ID performing the deletion
            transaction (Optional[str]): Optional transaction context
            soft_delete (bool): Move to the trash, as a CONNECTOR delete, exactly
                what the hard delete would remove. A record already in the trash
                is left alone.

        Returns:
            The ``delete_record`` result, whose ``eventData`` the caller publishes
            after its transaction commits; None when there was no such record.
        """
        pass

    @abstractmethod
    async def remove_user_access_to_record(
        self,
        connector_id: str,
        external_id: str,
        user_id: str,
        transaction: str | None = None
    ) -> None:
        """
        Remove a user's access to a record (for inbox-based deletions).

        Args:
            connector_id (str): Connector ID
            external_id (str): External record ID
            user_id (str): User ID to remove access from
            transaction (Optional[str]): Optional transaction context
        """
        pass

    async def remove_user_access_to_connector(
        self,
        connector_id: str,
        user_id: str,
        transaction: str | None = None,
    ) -> int:
        """Delete the user's own PERMISSION edges to the connector's records, record groups, user groups and roles,
        for a person the source no longer lets in (a suspended or deleted account). Grants through groups,
        teams or the organization are left alone. Returns how many edges were deleted."""
        raise NotImplementedError

    async def remove_grants_on_records_owned_by(
        self,
        connector_id: str,
        owner_ids: list[str],
        owned_group_ids: list[str] | None = None,
        transaction: str | None = None,
    ) -> int:
        """Delete every PERMISSION edge into the connector's records that are these owners' content, whoever holds the
        grant: content the source now shows to no one. A record is theirs when its stored owner (an OWNED_BY entity
        relation from the record) is one of these users or people, by node id, or when it belongs to one of the
        connector's record groups whose external id is in ``owned_group_ids`` (an owner's own drive, which also holds
        records written before owners were stored). The lookups start at the owners' nodes and at those groups. Grants
        on record groups and inherit edges stay. Returns how many edges were deleted."""
        raise NotImplementedError

    async def get_records_owned_by(
        self,
        connector_id: str,
        owner_ids: list[str],
        owned_group_ids: list[str] | None = None,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        """The connector's live records that are these owners' content, found as ``remove_grants_on_records_owned_by``
        finds them (stored owner or record group), each once, as ``{"externalRecordId", "mimeType"}`` items. A record in
        the trash is left out. A failed read raises."""
        raise NotImplementedError

    async def get_people_by_emails(
        self,
        emails: list[str],
        org_id: str,
        transaction: str | None = None,
    ) -> dict[str, list[str]]:
        """The people (``person`` nodes) of ``org_id`` with one of these emails, as ``{email: [person id, ...]}`` with every
        match in id order: PostgreSQL has no unique (org, email) key for people, so two can share an address, and a
        caller acting on a person's content must reach both. An email with no person is left out. People's emails are
        stored lowercased, so ``emails`` must be too. Each email is looked up by the (org, email) business key, never by a
        scan of every org's people. An empty ``org_id`` raises; another org than the bound one reads nothing. A failed read
        raises."""
        raise NotImplementedError

    async def get_record_group_grantees(
        self,
        connector_id: str,
        external_group_ids: list[str],
        transaction: str | None = None,
    ) -> dict[str, list[str]]:
        """For each of the connector's record groups whose external id is one of these, the ids of the users holding a
        PERMISSION edge on it. A group no user holds a grant on, or that is not stored, is left out. A failed read
        raises."""
        raise NotImplementedError

    async def get_user_granted_records(
        self,
        connector_id: str,
        user_id: str,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        """The connector's records the user holds a direct USER grant on, as ``{id, externalRecordId, recordType}``.
        Grants through groups, teams, the organization or inheritance are not included. A failed read raises: an
        empty list must mean the user holds no such grant, since callers add and remove grants from it."""
        raise NotImplementedError

    async def delete_orphan_nodes(
        self,
        org_id: str,
        collection: str,
        *,
        older_than_ms: int,
        after_key: str | None,
        limit: int,
        dry_run: bool,
        include_legacy_stub_users: bool = False,
    ) -> dict[str, Any]:
        """One page of the org's nodes of ``collection`` in key order after ``after_key``: the orphans among them are deleted.

        An orphan was last written before ``older_than_ms`` and, by collection:
        - a taxonomy collection: no record links it, and it is no merge loser or winner (aliases go with it);
        - ``person``: no edge at all;
        - ``orgs``: an external organisation of the org (``isExternal`` true, ``parentOrgId`` the org) with no edge at all;
        - ``users``: an inactive, undeleted node a connector wrote (``connectorStub`` true) whose only edges are BELONGS_TO
          an org. With ``include_legacy_stub_users`` a node without ``connectorStub`` and ``kind`` qualifies too;
          otherwise such nodes are only counted in ``legacy_candidates``.
        A node with neither timestamp never qualifies. The edge check is repeated where the node is deleted, so a link
        written meanwhile keeps it. ``dry_run`` selects the same nodes and deletes nothing.

        Returns ``{"examined", "deleted" (ids; would-delete in dry-run), "legacy_candidates", "next_key"}``;
        ``next_key`` is None after the last page. A failed read raises.

        Not abstract: the rule lives in ``common/orphan_nodes.py`` on the generic primitives.
        """
        from app.services.graph_db.common.orphan_nodes import sweep_orphan_page

        return await sweep_orphan_page(
            self, org_id, collection, older_than_ms=older_than_ms, after_key=after_key, limit=limit, dry_run=dry_run,
            include_legacy_stub_users=include_legacy_stub_users,
        )

    async def get_records_without_grants(
        self,
        connector_id: str,
        record_ids: list[str],
        transaction: str | None = None,
    ) -> list[str]:
        """Among ``record_ids``, the connector's records nobody can read: no PERMISSION edge to them from any
        principal (user, group, role, team, org) and no INHERIT_PERMISSIONS edge from them. Only the connector's
        records in its org are looked at. A failed read raises.

        Not abstract: the rule lives in ``common/full_sync_unlink.py`` on the generic primitives."""
        from app.services.graph_db.common.full_sync_unlink import records_without_grants

        return await records_without_grants(self, connector_id, record_ids, transaction)

    @abstractmethod
    async def get_uploaded_document_ids(
        self,
        connector_id: str,
        transaction: str | None = None,
        *,
        under_record_ids: list[str] | None = None,
        among: list[str] | None = None,
    ) -> list[str]:
        """Storage document ids of the uploaded files among a connector's (or KB's) records.

        ``under_record_ids`` limits it to those records and everything they contain
        (PARENT_CHILD / ATTACHMENT, as a delete cascades); ``among`` to these ids.
        Read before the records are deleted: afterwards nothing points at them.
        A failed query raises: an empty list must mean there are no uploads, since
        the delete then goes ahead without scheduling any file removal.
        """
        pass

    @abstractmethod
    async def delete_records_recursive(
        self,
        record_ids: list[str],
        connector_id: str,
        transaction: str | None = None,
        cascade_children: bool = True,  # noqa: FBT001, FBT002
        within_folder_id: str | None = None,
        *,
        include_trashed_roots: bool = False,
    ) -> dict:
        """Delete records and their owned descendants, scoped by connector_id.

        With *within_folder_id*, a root is deleted only if it sits under that
        folder through PARENT_CHILD / ATTACHMENT edges, checked in the same query
        as the delete; any other root is reported as failed and kept.

        A root in the trash is refused unless *include_trashed_roots*, which is
        for removing what the source no longer has.

        When *cascade_children* is True (default), traverses both PARENT_CHILD and
        ATTACHMENT edges — deleting an entire containment subtree (folders, nested
        files, etc.).  When False, only ATTACHMENT edges are traversed so child
        records linked via PARENT_CHILD survive (e.g. stories under a deleted epic).
        Survivors whose ``externalParentId`` points at a deleted root have that
        field cleared to null only if they already ``BELONGS_TO`` a RecordGroup.
        Each such survivor is reported under the ``reparented`` key as
        ``{record_id, record_group_id, inherits}`` (``inherits``: it inherited
        permissions from the deleted parent). The edge sweep below removes the
        hierarchy and inheritance edges that pointed at the deleted parent, and the
        caller must re-point them: at the deleted record's own parent when that
        parent is a record, and at the record group only when the deleted record
        hung directly off the group.

        All edges touching the deleted nodes are swept regardless of
        *cascade_children*, type docs removed, and a deleteRecord event emitted per
        record that carries a virtualRecordId (Qdrant cleanup).

        ``deleted_records`` lists every record removed as ``{record_id, name, counted}``.
        ``counted`` says whether the connector's record counts held it
        (``counted_in_stats``): a removal also takes folders, internal records and
        records already in the trash, which those counts never showed.
        """
        raise NotImplementedError

    @abstractmethod
    async def migrate_legacy_relation_edge(
        self,
        legacy_collection: str,
        legacy_relationship_type: str,
    ) -> dict:
        """Move the hierarchy edge onto its current name.

        The legacy names are passed in so the only module naming them is the
        migration that owns the rename; a guard test keeps them out of the rest.
        Arango renames the collection; Neo4j has no rename for a relationship
        type and recreates each edge under the new type.

        Idempotent: a store already on the new name reports ``already_current``
        and changes nothing.

        Returns:
            Dict: {"migrated": int, "already_current": bool}
        """
        raise NotImplementedError

    @abstractmethod
    async def soft_delete_records(
        self,
        record_ids: list[str],
        connector_id: str,
        *,
        delete_source: str,
        batch_id: str,
        deleted_by_user_id: str | None = None,
        follow: tuple[str, ...] = ("PARENT_CHILD", "ATTACHMENT"),
        transaction: str | None = None,
        within_folder_id: str | None = None,
        include_trashed_roots: bool = False,
    ) -> dict:
        """Move live records, and their live descendants, to the trash.

        Sets ``isDeleted``, ``deletedAtTimestamp``, ``deleteSource``,
        ``deleteBatchId`` and ``deletedByUserId`` in one transaction, in chunks.
        Nodes, edges, permissions and type docs are kept, so the batch can be
        restored as it was.

        Roots are scoped by ``connector_id`` (the KB id for a KB) and must be
        live, unless *include_trashed_roots*: a caller removing what the source
        no longer has also walks from a root already in the trash, which keeps
        its own batch while its live descendants are marked. Descendants are reached through hierarchy edges whose
        ``relationshipType`` is in ``follow``: both kinds for a folder subtree,
        ``("ATTACHMENT",)`` to leave PARENT_CHILD children alone, ``()`` for the
        roots only. A descendant already in the trash keeps its own batch.
        With *within_folder_id*, a root is taken only if that folder reaches it
        through PARENT_CHILD / ATTACHMENT edges, as ``delete_records_recursive``
        checks it.

        Returns ``success``, ``soft_deleted_records`` ({record_id, name, virtual_record_id, counted};
        ``counted`` as in ``delete_records_recursive``),
        ``failed_records`` (roots that were missing, trashed or out of scope),
        ``total_requested``, ``successfully_deleted`` (roots),
        ``failed_count``, ``virtual_record_ids`` (distinct, for vector cleanup),
        ``org_id`` and ``batch_id``. A failure raises; nothing is marked.
        """
        raise NotImplementedError

    @abstractmethod
    async def get_records_in_delete_batch(
        self,
        batch_id: str,
        org_id: str,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        """Every record in the trash under one ``deleteBatchId``, in this org.

        Each item is ``record`` (the stored document, ``_key`` set on both
        backends), ``parentId``, ``parentRelation`` (``PARENT_CHILD`` or
        ``ATTACHMENT``), ``parentIsDeleted``, ``parentBatchId`` and
        ``parentName`` for the record it hangs under (all None at a KB or group
        root), and ``isFile`` and ``fileMimeType`` from its type doc (None when
        it has none). A failed read raises.
        """
        raise NotImplementedError

    @abstractmethod
    async def list_trashed_records(
        self,
        connector_id: str,
        org_id: str,
        *,
        skip: int = 0,
        limit: int = 25,
        single_file_batches_only: bool = False,
        after: tuple[int, str] | None = None,
        count_cap: int | None = None,
        transaction: str | None = None,
    ) -> dict[str, Any]:
        """One page of what delete actions put in the trash in one connector (a KB), newest first.

        One item per delete batch, as restore brings a batch back whole. A
        batch's roots are its records in the trash, in ``org_id`` and
        ``connector_id``, with a ``deletedAtTimestamp`` and a ``deleteBatchId``,
        whose ``PARENT_CHILD`` or ``ATTACHMENT`` parent is not in the same batch:
        a folder deleted with its contents has one, a multi-select delete one
        per item selected. With ``single_file_batches_only``, only batches of
        one file are listed (what a file organizer may restore). Sorted by the
        batch's ``deletedAtTimestamp``, then batch id, both descending, and
        paged inside the query; ``total`` counts batches in a separate read.
        ``after`` is a keyset: the ``(batchDeletedAt, batchId)`` of the last
        batch already listed, so the page starts strictly after it in that
        order (``skip`` still applies on top). With ``count_cap``, ``total``
        stops counting at ``count_cap + 1`` batches.
        Each read walks only this connector's trash, through an index that
        holds only the trash, at a fixed cost per record, so a deleted folder's
        files never cost a read of their whole batch.

        Returns ``items`` and ``total``. Each item stands for one batch through
        its first root by key: ``record`` (that root's stored document, ``_key``
        set on both backends), ``parentId``, ``parentName`` and
        ``parentIsDeleted`` for the record it hangs under (None at the KB
        root), ``isFile``, ``fileMimeType`` and ``sizeInBytes`` from its type
        doc, ``rootCount`` (the batch's roots), ``otherRootNames`` (up to
        ``TRASH_LIST_OTHER_ROOT_NAMES`` other roots' names, by key),
        ``batchSize`` (records in the batch in this connector),
        ``deletedByName`` and ``deletedByEmail`` for the user in
        ``deletedByUserId`` (None when unknown), and ``batchId`` and
        ``batchDeletedAt``, the batch's sort key, for ``after``. A failed read
        raises.
        """
        raise NotImplementedError

    @abstractmethod
    async def restore_records(
        self,
        restores: list[dict[str, Any]],
        batch_id: str | None,
        transaction: str | None = None,
        *,
        connector_id: str | None = None,
        require_live_parent: bool = False,
    ) -> list[str]:
        """Bring records back from the trash; return the ids restored.

        Each item is ``{"id": key, "set": {field: value}}``; ``set`` (optional)
        is written as well, for an indexing status. An item may also carry
        ``reclaimExternalRecordId``, the external id it gave up, to take back
        within ``connector_id`` (required then): records in the trash outside
        this batch that hold it give it up, keeping it in
        ``trashedExternalRecordId`` behind a ``TRASHED_EXTERNAL_ID_PREFIX`` id.
        All or nothing: every item must still be in the trash under
        ``batch_id``, and no live record and no other item may hold an id being
        taken back, or nothing is written and the result is empty, so a restore
        racing a purge or another restore never brings back part of a batch.
        With ``require_live_parent``, every record an item hangs under (its
        ``PARENT_CHILD`` or ``ATTACHMENT`` parent) must also be live or among
        the items, checked in the same write, so a folder trashed after the
        caller looked keeps its file from coming back under it. A
        write the graph refuses partway also leaves every record as it was,
        even where each statement commits on its own (Neo4j by default). The
        delete fields (``isDeleted``, ``deletedAtTimestamp``, ``deleteSource``,
        ``deleteBatchId``, ``deletedByUserId``, the purge counters and
        ``trashedExternalRecordId``) are cleared. A failure raises.
        """
        raise NotImplementedError

    @abstractmethod
    async def get_purgeable_trashed_records(
        self,
        org_id: str,
        deleted_before: int,
        *,
        after: tuple[int, str] | None = None,
        limit: int = 500,
        max_attempts: int = 5,
        transaction: str | None = None,
    ) -> dict[str, Any]:
        """One page of this org's trash that the purge may remove, oldest first.

        A record qualifies while ``isDeleted`` is true and its
        ``deletedAtTimestamp`` is set and at most ``deleted_before``, and it has
        failed fewer than ``max_attempts`` purges. The walk is keyset by
        (``deletedAtTimestamp``, key), starting after ``after``. Records of a
        connector being deleted (``status`` DELETING), and records that still
        have a PARENT_CHILD or ATTACHMENT child of any state, are left out of
        the page but still move the cursor; ``held`` counts the second kind,
        which wait until their children are purged. ``liveHeld`` lists the ids
        of the held ones with at least one live PARENT_CHILD child (``isDeleted``
        not true), which nothing would ever purge. Returns ``records``
        (``trash_purge_row`` shapes), ``held``, ``liveHeld`` and ``next``, the
        ``after`` for the next page, or None after the last one. A failed read
        raises.
        """
        raise NotImplementedError

    def has_owed_copy_schema_gate(self) -> bool:
        """Whether ``accepts_owed_copy_fields`` can answer no on this store, so that a copy can be attached without its owed markers during
        an upgrade (only ArangoDB's validated schema can); on the others no such copy exists and the owed-copy repair has nothing to read."""
        return False

    async def accepts_owed_copy_fields(self) -> bool:
        """Whether the store takes the fields a duplicate copy carries while it owes enrichment (the owed markers and their due times, the
        reconcile token). True except on a store whose record schema is validated and does not declare them yet: while a mixed fleet is
        upgrading, a replica that writes them there is refused (and an older replica's schema would refuse the copy's later writes), so it
        writes the copy as before they existed and owes nothing."""
        return True

    @abstractmethod
    async def is_trash_walk_index_ready(self) -> bool:
        """Whether the index ``get_purgeable_trashed_records`` walks is built and usable.

        Without it the walk still answers correctly, but reads the whole trash for
        every page, so the purge waits for it instead. A failed read raises.
        """
        raise NotImplementedError

    @abstractmethod
    async def purge_trashed_records(
        self,
        record_ids: list[str],
        org_id: str,
        deleted_before: int,
        *,
        max_attempts: int = 5,
        transaction: str | None = None,
    ) -> dict[str, Any]:
        """Remove records from the trash for good: every edge, the type doc, the vertex and the blocks projected
        from it (by ``recordId``; on a store where they go after the commit, see ``_purge_blocks_of``).

        Each record is checked again inside the delete, after its write lock is
        taken: it must still be in the trash in ``org_id``, since
        ``deleted_before`` or earlier, under ``max_attempts`` failures, with its
        connector not being deleted and no record under it at all (PARENT_CHILD
        or ATTACHMENT, live or trashed), including one linked while the purge
        runs. A record restored meanwhile is left alone. All or nothing; a
        failure raises and removes nothing, and ``GraphLockUnavailableError``
        means the locks could not be taken, which says nothing about the
        records. Returns ``purged`` (the ``trash_purge_row`` of each record
        removed, read in the same write) and ``kept`` (records still stored in
        ``org_id`` and left in place). An id in neither is not stored, which
        includes one an earlier attempt removed although its answer was lost.
        """
        raise NotImplementedError

    @abstractmethod
    async def record_purge_failure(
        self,
        record_ids: list[str],
        org_id: str,
        error: str,
        transaction: str | None = None,
        *,
        failed_at: int | None = None,
    ) -> int:
        """Count one failed purge on each record still in the trash; return how many were counted.

        Adds one to ``purgeAttempts``, stores ``error`` in ``purgeLastError`` and
        ``failed_at`` (ms, now when None) in ``purgeLastFailedAt``. A record
        restored meanwhile is not touched. A failure raises.
        """
        raise NotImplementedError

    async def reset_stuck_purges(
        self,
        org_id: str,
        max_attempts: int,
        failed_before: int,
        *,
        limit: int = 1000,
        transaction: str | None = None,
    ) -> int:
        """Give up to ``limit`` stuck trashed records of the org their purge attempts back.

        A record qualifies while it is in the trash with a ``deletedAtTimestamp``,
        has failed ``max_attempts`` purges or more, and failed last at or before
        ``failed_before`` (``purgeLastFailedAt``; one without it counts as failed
        long ago). ``purgeAttempts`` goes back to 0; ``purgeLastError`` stays for
        diagnosis. Returns how many were reset. A failure raises.

        Not abstract: the rule lives in ``common/trash_rules.py`` on ``update_nodes_if``.
        """
        from app.services.graph_db.common.trash_rules import reset_stuck_purges

        return await reset_stuck_purges(self, org_id, max_attempts, failed_before, limit=limit, transaction=transaction)

    async def backfill_trash_timestamps(
        self,
        org_id: str,
        *,
        record_type: str,
        reasons: list[str],
        limit: int = 1000,
        transaction: str | None = None,
    ) -> int:
        """Stamp a ``deletedAtTimestamp`` on up to ``limit`` of the org's trashed records that lack one.

        A record qualifies while ``isDeleted`` is true, it has no
        ``deletedAtTimestamp``, its ``recordType`` is ``record_type`` and its
        ``reason`` is one of ``reasons``. It gets ``deletedAtTimestamp`` =
        its ``updatedAtTimestamp`` (now when it has none) and ``deleteSource``
        SYSTEM, which makes the purge pick it up. Returns how many were stamped;
        0 means none is left. A failure raises.

        Not abstract: the rule lives in ``common/trash_rules.py`` on ``update_nodes_if``.
        """
        from app.services.graph_db.common.trash_rules import backfill_trash_timestamps

        return await backfill_trash_timestamps(
            self, org_id, record_type=record_type, reasons=reasons, limit=limit, transaction=transaction,
        )

    @abstractmethod
    async def get_trash_purge_stats(
        self,
        org_id: str,
        max_attempts: int = 5,
        transaction: str | None = None,
    ) -> dict[str, Any]:
        """This org's trash, for the purge's gauges.

        ``trashed`` counts records in the trash with a ``deletedAtTimestamp``,
        ``stuck`` those that failed ``max_attempts`` purges, and
        ``oldestDeletedAt`` is the earliest ``deletedAtTimestamp`` among the rest
        (None when there are none). A failed read raises.
        """
        raise NotImplementedError

    @abstractmethod
    async def take_back_kept_record_group(self, group_id: str, transaction: str | None = None) -> bool:
        """Clear a record group's kept-for-the-trash mark, before a sync files a record under it.

        A write on the group itself, so it waits for a purge that is deleting the
        group (Neo4j locks the node; ArangoDB's purge locks the collections), and
        the purge, which checks the mark again under that lock, keeps a group taken
        back first. Returns False when the group is gone, deleted meanwhile, and
        the caller makes a new one; the answer comes from a read made after the
        write, since a Neo4j write that waited on a node deleted meanwhile still
        reports its row. A failure of any other kind raises.
        """
        raise NotImplementedError

    @abstractmethod
    async def purge_trash_kept_record_groups(
        self,
        org_id: str,
        *,
        limit: int = 100,
        transaction: str | None = None,
    ) -> list[str]:
        """Delete record groups kept only for the trash, once nothing belongs to them.

        A group the source removed while records in the trash still belonged to
        it is kept with ``isDeletedAtSource`` set (``on_record_group_deleted``).
        It goes with its edges once no record, live or trashed, and no child
        group belongs to it (BELONGS_TO, INHERIT_PERMISSIONS or
        ``recordGroupId``) and its connector is not being deleted, checked again
        inside the delete, so a record attached while it runs keeps the group. A group the source lists again has the mark cleared
        by its upsert and is never removed here. A group with no ``orgId`` (one
        a sync created from a record) belongs to its connector's org. Returns
        the ids removed, at most ``limit``. A failure raises.
        """
        raise NotImplementedError

    @abstractmethod
    async def delete_single_record(
        self,
        record_id: str,
        transaction: str | None = None,
    ) -> dict:
        """Delete one record vertex — no containment walk.

        Same post-inventory cleanup as ``delete_records_recursive`` (all edges,
        isOfType type doc, records vertex, optional deleteRecord payload) but
        inventory is only the given record. Children stay. Missing/empty id is a
        no-op success. ``deleted_records`` has the same entries.
        """
        raise NotImplementedError

    @abstractmethod
    async def delete_blocks_for_records(
        self,
        record_ids: list[str],
        transaction: str | None = None,
        *,
        only_if_record_gone: bool = False,
        raise_edge_errors: bool = False,
    ) -> int:
        """Delete the blocks projected from the given records, and their edges.

        Blocks hang off their record by ``recordId`` alone, so a record vertex
        can be removed without any of them going with it. Cross-file code edges
        point straight at a block, never at its record, and outlive the record
        sweep too -- both halves have to be removed here.

        ``only_if_record_gone``: the deleting statement skips a block while any
        record with its ``recordId`` exists (trashed included), checked on every
        batch. For a delete after the record's own delete committed: a record
        re-created under the same id meanwhile (a KB push key is a uuid5) keeps
        its new blocks. ``raise_edge_errors``: an edge or block that cannot be removed
        raises instead of being skipped while the rest goes (ArangoDB outside a
        transaction; the other stores remove both in one statement).

        Returns the number of block nodes removed.
        """
        raise NotImplementedError

    async def _purge_blocks_of(self, record_ids: list[str], transaction: str | None) -> None:
        """The blocks of records the purge just removed, on a store whose purge statement leaves them (Neo4j, ArangoDB).

        After the commit, in the delete's own batches: inside, a page's blocks could trip a transaction's memory cap or hold
        the purge's locks for a page's worth of block edges. With no caller transaction a failure is logged and not raised:
        the records are gone and still owed their events, and ``orphanCodeBlocks`` removes what is left. In a caller's
        transaction it raises, for the caller's unit to decide."""
        if not record_ids:
            return
        try:
            await self.delete_blocks_for_records(
                record_ids, transaction=transaction, only_if_record_gone=True, raise_edge_errors=True,
            )
        except Exception as exc:
            if transaction is not None:
                raise
            error_class.log_failure(
                self.logger, "graph.provider.step_failed", exc, include_error_text=False, level=logging.WARNING,
                op="purge_trashed_records", step="block_delete", records=len(record_ids),
            )

    async def delete_orphan_blocks(
        self,
        org_id: str,
        *,
        after: Any,  # noqa: ANN401 - the store's cursor, as the last page returned it
        limit: int,
        older_than_ms: int,
        dry_run: bool,
    ) -> dict[str, Any]:
        """One page of the org's code blocks, at most ``limit`` of them, after the cursor ``after`` (None: the first page): the
        blocks among them whose record no longer exists are deleted (``orphanCodeBlocks``).

        Each store walks one index in its order: Neo4j ``(orgId, recordGroupId, id)`` (cursor ``[recordGroupId, id]``),
        ArangoDB ``(orgId, recordId, qualifiedName)`` (cursor ``[recordId, qualifiedName]``), PostgreSQL the primary key
        (cursor: the block id). A block qualifies when no record with its
        ``recordId`` exists in any state, trashed included, and it was last written before ``older_than_ms``. A block with no
        ``recordId`` never does. The records read raises on failure (an outage is not an absence); the deleting statement
        checks the record again, so a stale read deletes nothing live. ``dry_run`` counts the same blocks and deletes nothing.

        Returns ``{"examined" (blocks in the page), "deleted" (blocks deleted; would-delete in dry-run), "records" (ids of
        the record-less blocks in the page), "next"}``; ``next`` is None after the last page.
        """
        raise NotImplementedError

    @abstractmethod
    async def sweep_deleted_connector_writes(
        self, connector_id: str, record_group_ids: Sequence[str] = (),
    ) -> tuple[int, int]:
        """One pass over a deleted connector: remove the blocks and stage states that still
        carry its ``connectorId``, which indexing already in flight can write after the delete.
        A store that writes an edge without checking its ends also removes the record links
        that carry one of the connector's ``record_group_ids``: the code graph writes a file's
        edges after its blocks, and those edges carry no ``connectorId``.

        Returns ``(removed, left)``, ``left`` being what a count finds right after. Raises when
        the store does. Never call it for a connector that still exists: it removes all of them.
        """
        raise NotImplementedError

    @abstractmethod
    async def delete_connector_instance(
        self,
        connector_id: str,
        org_id: str,
        transaction: str | None = None
    ) -> dict[str, Any]:
        """
        Delete a connector instance and all its related data.

        This method performs a comprehensive deletion of:
        - All records associated with the connector
        - All record groups, roles, groups, drives
        - All edges (permissions, relations, classifications)
        - The connector app node itself
        - Org-app relation edges

        Departments are NOT deleted (org reference data). Categories, topics and
        languages that only this connector's records linked go with it
        (``delete_unlinked_taxonomy_nodes``); those other records link stay.
        Users are NOT deleted - only userAppRelation edges are removed.

        Without ``transaction`` it is not one transaction: a connector of any size goes in
        steps that each commit, the app last, and the next call finishes what a stopped one
        left. With one, everything is in it, so it has to fit: a connector that holds little.

        Args:
            connector_id (str): The connector instance ID
            org_id (str): The organization ID for validation
            transaction (Optional[str]): Optional transaction context

        Returns:
            Dict[str, Any]: Dictionary containing:
                - success (bool): Whether deletion was successful
                - virtual_record_ids (List[str]): List of virtual record IDs for Qdrant cleanup
                - connector_name (str | None): The app's type/Connectors enum value —
                  needed by the vector cleanup consumer to resolve which collection(s)
                  this connector's data lives in under a per-connector-type strategy
                - deleted_records_count (int): Number of records deleted
                - deleted_record_groups_count (int): Number of record groups deleted
                - deleted_roles_count (int): Number of roles deleted
                - deleted_groups_count (int): Number of groups deleted
                - deleted_drives_count (int): Number of drives deleted
                - error (str, optional): Error message if deletion failed
                - partial (bool, optional): with ``success`` False, the delete
                  stopped part way: some of the connector is gone (its grants
                  first), the app is still there, and a retry of the same call
                  finishes it. The caller keeps the connector marked as being
                  deleted. Also when the store could not say whether an earlier
                  call deleted something. Absent or False with ``success`` False:
                  nothing was deleted.
        """
        pass

    @abstractmethod
    async def organization_exists(
        self,
        organization_name: str,
        is_external: bool = False,  # noqa: FBT001, FBT002
    ) -> bool:
        """
        Check if an organization exists.

        Args:
            organization_name (str): Organization name
            is_external (bool): Filter by external flag (default False)

        Returns:
            bool: True if exists, False otherwise
        """
        pass


    @abstractmethod
    async def get_user_sync_state(
        self,
        user_email: str,
        service_type: str,
        transaction: str | None = None,
        *,
        org_id: str,
    ) -> dict | None:
        """
        Get user's sync state for a specific service.

        Args:
            user_email (str): User email
            service_type (str): Service/connector type
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: Sync state relation document if found, None otherwise
        """
        pass

    @abstractmethod
    async def update_user_sync_state(
        self,
        user_email: str,
        state: str,
        service_type: str,
        transaction: str | None = None,
        *,
        org_id: str,
    ) -> dict | None:
        """
        Update user's sync state for a specific service.

        Args:
            user_email (str): User email
            state (str): Sync state (NOT_STARTED, RUNNING, PAUSED, COMPLETED)
            service_type (str): Service/connector type
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: Updated relation document if successful, None otherwise
        """
        pass

    @abstractmethod
    async def get_drive_sync_state(
        self,
        drive_id: str,
        transaction: str | None = None
    ) -> dict | None:
        """
        Get drive's sync state.

        Args:
            drive_id (str): Drive ID
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: Drive document with sync state if found, None otherwise
        """
        pass

    @abstractmethod
    async def update_drive_sync_state(
        self,
        drive_id: str,
        state: str,
        transaction: str | None = None
    ) -> dict | None:
        """
        Update drive's sync state.

        Args:
            drive_id (str): Drive ID
            state (str): Sync state (NOT_STARTED, RUNNING, PAUSED, COMPLETED)
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: Updated drive document if successful, None otherwise
        """
        pass

    # ==================== Page Token Operations ====================

    # ==================== Connector Registry Operations ====================

    @abstractmethod
    async def check_connector_name_exists(
        self,
        collection: str,
        instance_name: str,
        scope: str,
        org_id: str | None = None,
        user_id: str | None = None,
        transaction: str | None = None,
        exclude_connector_id: str | None = None,
    ) -> bool:
        """
        Check if a connector instance name already exists for the given scope.

        Args:
            collection: Collection name (e.g., "apps")
            instance_name: Name to check (will be normalized: lowercase, trimmed)
            scope: Connector scope ("personal" or "team")
            org_id: Organization ID (required for team scope)
            user_id: User ID (required for personal scope)
            transaction: Optional transaction ID
            exclude_connector_id: Connector being renamed; never counts as a clash with itself

        Returns:
            bool: True if name exists, False if available
        """
        pass

    @abstractmethod
    async def batch_update_connector_status(
        self,
        collection: str,
        connector_keys: list[str],
        *,
        is_active: bool,
        is_agent_active: bool,
        transaction: str | None = None,
    ) -> int:
        """
        Batch update isActive and isAgentActive status for multiple connectors.

        Args:
            collection: Collection name (e.g., "apps")
            connector_keys: List of connector instance keys to update
            is_active: New isActive value
            is_agent_active: New isAgentActive value
            transaction: Optional transaction ID

        Returns:
            int: Number of connectors updated
        """
        pass

    @abstractmethod
    async def get_user_connector_instances(
        self,
        collection: str,
        user_id: str,
        org_id: str,
        team_scope: str,
        personal_scope: str,
        transaction: str | None = None,
        *,
        apply_access_limit: bool = False,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """
        Get all connector instances accessible to a user (personal + team).
        A failed read is ``[]`` unless ``raise_on_error``, which raises the store's error.

        Args:
            collection: Collection name (e.g., "apps")
            user_id: User ID
            org_id: Organization ID; only apps linked to it by an org-app edge are returned
            team_scope: Team scope value (e.g., "team")
            personal_scope: Personal scope value (e.g., "personal")
            transaction: Optional transaction ID
            apply_access_limit: Leave out a limited connector (``accessLimit`` set) unless it is
                of ``org_id`` and its limit names the user: its creator is listed it, linked or not.
                A connectors page for a member sets it; an admin's leaves it off.

        Returns:
            List[Dict]: List of connector instance documents
        """
        pass

    @abstractmethod
    async def get_filtered_connector_instances(
        self,
        collection: str,
        edge_collection: str,
        org_id: str,
        user_id: str,
        scope: str | None = None,
        search: str | None = None,
        skip: int = 0,
        limit: int = 20,
        *,
        exclude_kb: bool = True,
        kb_connector_type: str | None = None,
        is_admin: bool = False,
        is_authenticated: bool | None = None,
        is_active: bool | None = None,
        connector_type_filter: str | None = None,
        is_configured: bool | None = None,
        is_agent_active: bool | None = None,
        allowed_connector_types: list[str] | None = None,
        transaction: str | None = None,
        apply_access_limit: bool = False,
        raise_on_error: bool = False,
    ) -> tuple[list[dict], int]:
        """
        Get filtered connector instances with pagination.
        A failed read is ``([], 0)`` unless ``raise_on_error``, which raises the store's error.

        Args:
            collection: Collection name (e.g., "apps")
            edge_collection: Edge collection for org-app relation
            org_id: Organization ID; only apps linked to it through ``edge_collection`` are returned
            user_id: User ID. With or without ``scope``, a connector that is not
                team-scoped is returned only when this user created it, admins
                included.
            scope: Optional scope filter ("personal" or "team")
            search: Optional search query (searches name, type, appGroup)
            skip: Number of items to skip
            limit: Maximum number of items to return
            exclude_kb: Whether to exclude KB connector
            kb_connector_type: KB connector type to exclude
            is_admin: When True the caller sees all team-scoped connectors in the
                org regardless of edge membership.  When False only connectors
                reachable via the user's ``userAppRelation`` edge (direct or
                through team ``PERMISSION`` edges) are returned.
            is_authenticated: Optional filter on isAuthenticated field
            is_active: Optional filter on isActive field
            connector_type_filter: Optional exact match on connector type field
            is_configured: Optional filter on isConfigured field
            is_agent_active: Optional filter on isAgentActive field
            allowed_connector_types: When set, only connectors whose type is in
                this list are counted and returned
            transaction: Optional transaction ID
            apply_access_limit: Leave out a limited connector (``accessLimit`` set), in the
                count too, unless it is of ``org_id`` and its limit names the user, whatever
                ``scope``. Independent of ``is_admin``, which only widens past edges.

        Returns:
            Tuple of (documents, total_count):
                - List of connector documents
                - Total count of matching documents
        """
        pass

    @abstractmethod
    async def store_page_token(
        self,
        channel_id: str,
        resource_id: str,
        user_email: str,
        token: str,
        expiration: str | None = None,
        transaction: str | None = None
    ) -> dict | None:
        """
        Store page token for a channel/resource.

        Args:
            channel_id (str): Channel ID
            resource_id (str): Resource ID
            user_email (str): User email
            token (str): Page token
            expiration (Optional[str]): Token expiration
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: Stored token document if successful, None otherwise
        """
        pass

    @abstractmethod
    async def get_page_token_db(
        self,
        channel_id: str | None = None,
        resource_id: str | None = None,
        user_email: str | None = None,
        transaction: str | None = None
    ) -> dict | None:
        """
        Get page token for specific channel/resource/user.

        Args:
            channel_id (Optional[str]): Channel ID filter
            resource_id (Optional[str]): Resource ID filter
            user_email (Optional[str]): User email filter
            transaction (Optional[Any]): Optional transaction context

        Returns:
            Optional[Dict]: Token document if found, None otherwise
        """
        pass

    # ==================== Utility Operations ====================

    @abstractmethod
    async def check_collection_has_document(
        self,
        collection_name: str,
        document_id: str,
        transaction: str | None = None
    ) -> bool:
        """
        Check if a document exists in a collection.

        Args:
            collection_name (str): Collection name
            document_id (str): Document ID/key
            transaction (Optional[Any]): Optional transaction context

        Returns:
            bool: True if document exists, False otherwise
        """
        pass

    @abstractmethod
    async def check_edge_exists(
        self,
        from_key: str,
        to_key: str,
        edge_collection: str,
        transaction: str | None = None
    ) -> bool:
        """
        Check if an edge exists between two nodes.

        Args:
            from_key (str): Source node key
            to_key (str): Target node key
            edge_collection (str): Edge collection name
            transaction (Optional[Any]): Optional transaction context

        Returns:
            bool: True if edge exists, False otherwise
        """
        pass

    @abstractmethod
    async def get_failed_records_by_org(
        self,
        org_id: str,
        connector_id: str
    ) -> list[dict]:
        """
        Get all failed records for an organization and connector.

        Generic method for getting records with indexing status FAILED.
        Records in the trash are left out.

        Args:
            org_id (str): Organization ID
            connector_id (str): Connector ID

        Returns:
            List[Dict]: List of failed record documents
        """
        pass

    @abstractmethod
    async def check_toolset_instance_in_use(
        self,
        instance_id: str,
        transaction: str | None = None
    ) -> list[str]:
        """
        Check if a toolset instance is currently in use by any active agents.

        This method finds all toolset nodes with the given instanceId and checks
        if any non-deleted agents are using them.

        Args:
            instance_id (str): Toolset instance ID to check
            transaction (Optional[str]): Optional transaction ID

        Returns:
            List[str]: List of agent names that are using the toolset instance.
                      Empty list if not in use.
        """
        pass

    @abstractmethod
    async def check_api_toolset_in_use(
        self,
        instance_id: str,
        transaction: str | None = None
    ) -> list[str]:
        """
        Names of the non-deleted agents that may call an operation of the API toolset
        (an `apiToolsetTools` entry starting with `"<instance_id>:"`).

        Returns:
            List[str]: Agent names; empty when no agent uses the toolset.
        """
        pass

    @abstractmethod
    async def check_mcp_instance_in_use(
        self,
        instance_id: str,
        transaction: str | None = None
    ) -> list[str]:
        """
        Names of the non-deleted agents that have the MCP server instance attached.

        Args:
            instance_id (str): MCP server instance ID to check
            transaction (Optional[str]): Optional transaction ID

        Returns:
            List[str]: Agent names; empty when no agent uses the instance.
        """
        pass

    @abstractmethod
    async def get_agents_using_mcp_instance(
        self,
        instance_id: str,
        org_id: str,
        transaction: str | None = None
    ) -> list[dict[str, str]]:
        """
        The non-deleted agents of ``org_id`` that have the MCP server instance attached, as
        ``{"id": agent key, "name": agent name}``, one per agent. An agent of another org is never listed.
        """
        pass

    @abstractmethod
    async def check_connector_in_use(
        self,
        connector_id: str,
        transaction: str | None = None
    ) -> list[dict[str, Any]]:
        """
        Check if a connector is currently in use by any active agents.

        Finds all agentKnowledge nodes referencing the given connectorId and
        returns the names of non-deleted agents of the bound organization linked to them via
        agentHasKnowledge edges.
        With each name comes whom the agent searches as.

        Args:
            connector_id (str): Connector ID to check.
            transaction (Optional[str]): Optional transaction ID.

        Returns:
            One entry per agent: ``id``, ``name``, and what says whom it searches as
            (``createdBy``, ``isServiceAccount``, ``serviceAccountUserId``). Empty list if not in use.
        """
        pass

    # ==================== Knowledge Hub Operations ====================

    # The listing reads page by keyset, and raise on failure rather than returning
    # an empty page: an empty listing is indistinguishable from "you may see
    # nothing here".

    @abstractmethod
    async def get_knowledge_hub_root_nodes_v2(
        self,
        user_key: str,
        org_id: str,
        user_app_ids: list[str],
        limit: int,
        sort_field: str = "name",
        sort_dir: str = "ASC",
        *,
        after: dict[str, Any] | None = None,
        origins: list[str] | None = None,
        node_types: list[str] | None = None,
        only_containers: bool = False,
        search_query: str | None = None,
        record_types: list[str] | None = None,
        indexing_status: list[str] | None = None,
        created_at: dict[str, int | None] | None = None,
        updated_at: dict[str, int | None] | None = None,
        size: dict[str, int | None] | None = None,
        connector_ids: list[str] | None = None,
        direction: str = "next",
        include_ids: bool = False,
        transaction: str | None = None,
        names_only: bool = False,
        exclude_app_ids: frozenset[str] = frozenset(),
        author_ids: list[str] | None = None,
        modifier_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """The root listing (Apps), and a global search's Apps partition.

        An App has no author or last editor, so ``author_ids`` and ``modifier_ids`` leave no row.

        Returns the partitioned envelope every v2 read returns:
        ``{"partitions": [{partitionId, partitionKind, appId, rows, hasMore,
        exhausted, total, countsByType, ids}], "scope": ...}``. Each row carries
        the comparator's own ``sortKey``/``nullRank``, which is what lets the
        cursor and the cross-partition merge use one ordering rather than two
        implementations of it.
        """
        pass

    async def get_hidden_app_ids(
        self, app_ids: list[str], transaction: str | None = None,
    ) -> list[str]:
        """The Apps among ``app_ids`` marked ``isHidden`` (a project's own file
        collection): left out of top-level listings and unscoped search, still
        reachable by id."""
        raise NotImplementedError

    @abstractmethod
    async def get_knowledge_hub_access_context_v2(
        self,
        user_key: str,
        org_id: str,
        *,
        transaction: str | None = None,
    ) -> dict[str, list[str]]:
        """``{"grantee_ids": [...], "gated_app_ids": [...]}`` for one request.

        Every other v2 method takes both, so they are resolved once here instead
        of re-derived inside each query.
        """
        pass

    # ==================== Knowledge Base Operations ====================

    @abstractmethod
    async def get_knowledge_hub_breadcrumbs(
        self,
        node_id: str,
        user_key: str,
        org_id: str,
        transaction: str | None = None
    ) -> list[dict[str, Any]]:
        """
        Get breadcrumb trail for a node, filtered to what the caller can see.

        Ancestors without a permission role are omitted and the walk continues past
        them, so a node renders under its nearest visible ancestor -- matching where
        browse shows it. Returns [] when the node itself is not visible.

        Args:
            node_id: Node ID to get breadcrumbs for
            user_key: Graph user key; required, not optional
            org_id: Organization ID for org scoping
            transaction: Optional transaction context

        Returns:
            List of visible breadcrumb items from root to current node
        """
        pass

    @abstractmethod
    async def get_knowledge_hub_context_permissions(
        self,
        user_key: str,
        org_id: str,
        parent_id: str | None,
        transaction: str | None = None,
        parent_type: str | None = None,
    ) -> dict[str, Any]:
        """
        Get user's context-level permissions (for upload, create folder, etc.).

        Args:
            user_key: User's internal key
            org_id: Organization ID
            parent_id: Parent node ID (None for root)
            transaction: Optional transaction context

        Returns:
            Dict with role and capability flags
        """
        pass

    @abstractmethod
    async def get_knowledge_hub_filter_options(
        self,
        user_key: str,
        org_id: str,
        transaction: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """
        Get available filter options (KBs and Apps) for a user.
        A failed read is ``{"apps": []}`` unless ``raise_on_error``, which raises the store's error.

        Args:
            user_key: User's internal key
            org_id: Organization ID
            transaction: Optional transaction context

        Returns:
            Dict with 'kbs' and 'apps' lists containing {id, name}
        """
        pass

    @abstractmethod
    async def get_knowledge_hub_node_access(
        self,
        node_id: str,
        user_key: str,
        org_id: str,
        folder_mime_types: list[str],
        transaction: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Resolve a node to its metadata ONLY if it belongs to org_id and user_key
        holds any permission role on it.

        Returns a dict with keys: id, name, nodeType, subType, connector,
        connectorId (the node's app, which the link rule reads), webUrl,
        recordType, indexingStatus, userRole.
        Returns None for missing nodes AND for permission-denied — callers
        must not distinguish between the two cases.

        Args:
            node_id: Node ID (record _key, recordGroup _key, or app _key)
            user_key: User's internal key
            org_id: Organization ID
            folder_mime_types: MIME types that classify a record as a folder
            transaction: Optional transaction context
        """
        pass

    @abstractmethod
    async def get_linked_records(
        self,
        record_id: str,
        org_id: str,
        user_key: str,
        relation_types: list[str],
        limit: int = 10,
        transaction: str | None = None,
        *,
        created_at: dict[str, int | None] | None = None,
        updated_at: dict[str, int | None] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Return cross-reference edges (anything except PARENT_CHILD / ATTACHMENT)
        enriched with recordName, recordType, connectorName, connectorId (the record's app, which the link rule reads), webUrl,
        permission-filtered and bounded, in a single query.

        Args:
            record_id: Source record ID (_key)
            org_id: Organization ID (used to scope results)
            user_key: User's internal key (used for permission filtering)
            relation_types: Relation types to include (e.g. LINKED_TO, RELATED, BLOCKS …)
            limit: Maximum number of results to return
            transaction: Optional transaction context
            created_at / updated_at: ``{"gte", "lte"}`` bounds (a chat turn's dates) on each linked record's date as
                the knowledge hub listing dates it, applied in the read before any cut. None (the default): the read is
                exactly the undated one.

        Returns:
            List of dicts with id, name, recordType, connectorName, connectorId, webUrl,
            relationshipType, hasChildren.
        """
        pass

    @abstractmethod
    async def get_knowledge_hub_parent_node(
        self,
        node_id: str,
        folder_mime_types: list[str],
        transaction: str | None = None
    ) -> dict[str, Any] | None:
        """
        Get the parent node of a given node.

        Args:
            node_id: Node ID
            folder_mime_types: List of MIME types that indicate folders
            transaction: Optional transaction context

        Returns:
            Dict with parent node info or None if at root
        """
        pass

    @abstractmethod
    async def validate_folder_exists_in_kb(
        self,
        kb_id: str,
        folder_id: str,
        transaction: str | None = None
    ) -> bool:
        """
        Validate that a folder exists in a knowledge base.

        Args:
            kb_id (str): Knowledge base ID
            folder_id (str): Folder ID
            transaction (Optional[str]): Optional transaction ID

        Returns:
            bool: True if folder exists in KB, False otherwise
        """
        pass

    @abstractmethod
    async def _validate_folder_creation(
        self,
        kb_id: str,
        user_id: str,
        org_id: str | None = None,
    ) -> dict:
        """
        Validate user permissions for folder creation.

        Args:
            kb_id (str): Knowledge base ID
            user_id (str): User ID (internal key)

        Returns:
            Dict: Validation result with 'valid' key and user info
        """
        pass

    @abstractmethod
    async def get_message_id_header_by_key(
        self,
        record_key: str,
        collection: str,
        transaction: str | None = None
    ) -> str | None:
        """
        Get messageIdHeader field from a mail record by its key.

        Args:
            record_key (str): Record key (_key or id)
            collection (str): Collection name (e.g., "records" or "mails")
            transaction (Optional[str]): Optional transaction ID

        Returns:
            Optional[str]: messageIdHeader value if found, None otherwise
        """
        pass

    @abstractmethod
    async def check_connector_name_uniqueness(
        self,
        instance_name: str,
        scope: str,
        org_id: str,
        user_id: str,
        collection: str,
        edge_collection: str | None = None,
        transaction: str | None = None
    ) -> bool:
        """
        Check if connector instance name is unique based on scope.

        Args:
            instance_name (str): Name to check
            scope (str): Connector scope (personal/team)
            org_id (str): Organization ID
            user_id (str): User ID (for personal scope)
            collection (str): Collection name for connector instances
            edge_collection (Optional[str]): Edge collection for org-connector relationship (for team scope)
            transaction (Optional[str]): Optional transaction ID

        Returns:
            bool: True if name is unique, False if already exists
        """
        pass

    @abstractmethod
    async def get_connector_instances_with_filters(
        self,
        collection: str,
        scope: str | None = None,
        user_id: str | None = None,
        *,
        is_admin: bool = False,
        search: str | None = None,
        page: int = 1,
        limit: int = 20,
        transaction: str | None = None,
    ) -> tuple[list[dict], int]:
        """
        Get connector instances with filters, pagination, and access control.

        Args:
            collection (str): Collection name
            scope (Optional[str]): Scope filter (personal/team)
            user_id (Optional[str]): User ID for access control
            is_admin (bool): Whether the user is an admin
            search (Optional[str]): Search query
            page (int): Page number (1-indexed)
            limit (int): Number of items per page
            transaction (Optional[str]): Optional transaction ID

        Returns:
            Tuple[List[Dict], int]: (List of connector instances, total count)
        """
        pass

    @abstractmethod
    async def count_connector_instances_by_scope(
        self,
        collection: str,
        scope: str,
        user_id: str | None = None,
        *,
        is_admin: bool = False,
        transaction: str | None = None,
    ) -> int:
        """
        Count connector instances by scope with access control.

        Args:
            collection (str): Collection name
            scope (str): Scope filter (personal/team)
            user_id (Optional[str]): User ID for access control
            is_admin (bool): Whether the user is an admin
            transaction (Optional[str]): Optional transaction ID

        Returns:
            int: Count of connector instances
        """
        pass

    # ==================== Team Operations ====================

    @abstractmethod
    async def get_team_with_users(
        self,
        team_id: str,
        org_id: str,
        user_key: str,
        transaction: str | None = None,
        *,
        include_service_accounts: bool = False,
        is_org_admin: bool = False,
    ) -> dict | None:
        """
        Get a single team with its members and permissions.

        Args:
            team_id (str): Team ID
            org_id (str): Caller's organization ID; the team is only returned
                when it belongs to this org
            user_key (str): Current user's key (for permission checking)
            transaction (Optional[str]): Optional transaction ID
            include_service_accounts (bool): Whether machine identities belong
                among the members. Off by default: every account joins the
                organisation's All team when it is created, and a member row
                carries the `userId` that binds an agent to a service account.
                Only an organisation administrator sees them.
            is_org_admin (bool): The caller administers the organisation, so
                canEdit/canManageMembers/canDelete are true whatever their own
                role on the team (canDelete stays false for the All team).

        Returns:
            Optional[Dict]: Team data with members and permissions, None if not found
        """
        pass

    @abstractmethod
    async def get_user_team_roles(self, user_key: str, org_id: str, transaction: str | None = None) -> list[dict]:
        """
        Every team of ``org_id`` the user is in, with their role there (``OWNER`` administers it).

        Returns ``[{"teamId": <team key>, "role": <role>}]``; raises when the graph cannot be read, so a
        caller never takes an unreadable membership for none (the control plane's MembershipPort).
        """

    @abstractmethod
    async def get_user_teams(
        self,
        user_key: str,
        search: str | None = None,
        page: int = 1,
        limit: int = 100,
        created_by: str | None = None,
        created_after: int | None = None,
        created_before: int | None = None,
        transaction: str | None = None,
        *,
        include_service_accounts: bool = False,
        org_id: str | None = None,
        is_org_admin: bool = False,
        raise_on_error: bool = False,
    ) -> tuple[list[dict], int]:
        """
        Get all teams that a user is a member of, or every team in the
        organisation when the caller administers it.

        Args:
            user_key (str): User's key
            search (Optional[str]): Search query for team name or description
            page (int): Page number (1-indexed)
            limit (int): Number of items per page
            created_by (Optional[str]): Filter by creator user key
            created_after (Optional[int]): Filter teams created after this timestamp (ms)
            created_before (Optional[int]): Filter teams created before this timestamp (ms)
            transaction (Optional[str]): Optional transaction ID
            include_service_accounts (bool): Whether machine identities belong
                among the members. Off by default: every account joins the
                organisation's All team when it is created, and a member row
                carries the `userId` that binds an agent to a service account.
                Only an organisation administrator sees them.
            org_id (Optional[str]): Caller's organization ID. Used only with
                is_org_admin.
            is_org_admin (bool): With org_id, list every team in that
                organisation (not only the caller's), each with
                canEdit/canManageMembers/canDelete as for get_team_with_users.
            raise_on_error (bool): Raise a failed read instead of answering that there is none.

        Returns:
            Tuple[List[Dict], int]: (List of teams with members and permissions, total count)
        """
        pass

    @abstractmethod
    async def find_team_by_name(
        self,
        org_id: str,
        name: str,
        exclude_team_id: str | None = None,
        transaction: str | None = None,
    ) -> dict | None:
        """
        Find a team in an organisation whose name matches, ignoring case and
        surrounding whitespace.

        Args:
            org_id (str): Organization ID
            name (str): Name to look for
            exclude_team_id (Optional[str]): A team to skip, so renaming a team
                to its own name is not a clash
            transaction (Optional[str]): Optional transaction ID

        Returns:
            Optional[Dict]: {"id", "name"} of the first match, None if none
        """
        pass

    @abstractmethod
    async def get_team_users(
        self,
        team_id: str,
        org_id: str,
        user_key: str,
        search: str | None = None,
        page: int = 1,
        limit: int = 100,
        transaction: str | None = None,
        *,
        include_service_accounts: bool = False,
    ) -> dict | None:
        """
        Get all users in a specific team.

        Args:
            team_id (str): Team ID
            org_id (str): Organization ID
            user_key (str): Current user's key (for permission checking)
            search (Optional[str]): Search query for member name or email
            page (int): Page number (1-indexed)
            limit (int): Number of members per page
            transaction (Optional[str]): Optional transaction ID
            include_service_accounts (bool): Whether machine identities belong
                among the members. Off by default: every account joins the
                organisation's All team when it is created, and a member row
                carries the `userId` that binds an agent to a service account.
                Only an organisation administrator sees them.

        Returns:
            Optional[Dict]: Team data with paginated members, None if not found
        """
        pass

    @abstractmethod
    async def delete_team_member_edges(
        self,
        team_id: str,
        user_ids: list[str],
        transaction: str | None = None
    ) -> list[dict]:
        """
        Delete edges to remove team members.

        Args:
            team_id (str): Team ID
            user_ids (List[str]): List of user IDs to remove from team
            transaction (Optional[str]): Optional transaction ID

        Returns:
            List[Dict]: List of deleted permission edges (OLD values)

        Raises:
            Exception: the delete failed. Inside a transaction a write conflict must reach its owner to re-run the block.
        """
        pass

    @abstractmethod
    async def batch_update_team_member_roles(
        self,
        team_id: str,
        user_roles: list[dict[str, str]],
        timestamp: int,
        transaction: str | None = None
    ) -> list[dict]:
        """
        Batch update user roles in a team.

        Args:
            team_id (str): Team ID
            user_roles (List[Dict[str, str]]): List of {userId: str, role: str} dictionaries
            timestamp (int): Timestamp for updatedAtTimestamp field
            transaction (Optional[str]): Optional transaction ID

        Returns:
            List[Dict]: List of updated permission edges

        Raises:
            Exception: the update failed. Inside a transaction a write conflict must reach its owner to re-run the block.
        """
        pass

    @abstractmethod
    async def delete_all_team_permissions(
        self,
        team_id: str,
        transaction: str | None = None
    ) -> None:
        """
        Delete all permissions for a team.

        Args:
            team_id (str): Team ID
            transaction (Optional[str]): Optional transaction ID

        Returns:
            None
        """
        pass

    @abstractmethod
    async def get_team_owner_removal_info(
        self,
        team_id: str,
        user_ids: list[str],
        transaction: str | None = None
    ) -> dict[str, Any]:
        """
        Get information about owners being removed and active owner count for a team.

        Args:
            team_id (str): Team ID
            user_ids (List[str]): List of user IDs to check
            transaction (Optional[str]): Optional transaction ID

        Returns:
            Dict with keys:
                - owners_being_removed (List[str]): User IDs of owners being removed
                - total_owner_count (int): Number of active owners in the team
                - inactive_owners (List[str]): Those of owners_being_removed who are not active (removed or
                  deactivated), so not in total_owner_count
        """
        pass

    @abstractmethod
    async def get_team_permissions_and_owner_count(
        self,
        team_id: str,
        user_ids: list[str],
        transaction: str | None = None
    ) -> dict[str, Any]:
        """
        Get team info, current permissions for specific users, and active owner count.

        Args:
            team_id (str): Team ID
            user_ids (List[str]): List of user IDs to get permissions for
            transaction (Optional[str]): Optional transaction ID

        Returns:
            Dict with keys:
                - team (Dict): Team document
                - permissions (Dict[str, str]): Map of user_id -> role
                - owner_count (int): Number of active owners in the team
                - inactive_owners (List[str]): Those of user_ids who are owners but not active (removed or
                  deactivated), so not in owner_count
        """
        pass

    # ==================== User Operations ====================

    @abstractmethod
    async def get_organization_users(
        self,
        org_id: str,
        search: str | None = None,
        page: int = 1,
        limit: int = 100,
        transaction: str | None = None,
        *,
        include_service_accounts: bool = False,
        raise_on_error: bool = False,
        match_email: bool = True,
    ) -> tuple[list[dict], int]:
        """
        Get users in an organization with pagination and search.

        Args:
            org_id (str): Organization ID
            search (Optional[str]): Search query for user name or email
            page (int): Page number (1-indexed)
            limit (int): Number of items per page
            transaction (Optional[str]): Optional transaction ID
            include_service_accounts (bool): Whether machine identities belong
                in the answer. Off by default, because this is the directory of
                people and a service account's id is what binds an agent to it.
                Only an organisation administrator may turn it on.
            raise_on_error (bool): Raise a failed read instead of answering no users.
            match_email (bool): Whether ``search`` also matches the email. False
                (the install hides emails, ``HIDE_EMAIL``) matches the name alone,
                and not a name that holds an address ("@"), as connectors store
                for a person without one. The rows and the count both follow it.

        Returns:
            Tuple[List[Dict], int]: (List of users, total count)
        """
        pass

    @abstractmethod
    async def get_agent(
        self, agent_id: str, org_id: str | None = None, transaction: str | None = None, *, raise_on_error: bool = False
    ) -> dict | None:
        """
        Fetch the complete agent document with linked graph data.

        Does NOT perform any permission check — callers must invoke
        ``check_agent_permission`` separately before calling this method.

        Args:
            agent_id:    The agent key / ID.
            org_id:      The organisation key (optional).  When provided,
                         ``shareWithOrg`` is resolved against that specific
                         org's permission edge.  When omitted, ``shareWithOrg``
                         is ``True`` if *any* ORG permission edge exists on the
                         agent, ensuring the flag is never incorrectly ``False``
                         when the caller does not carry an org scope token.
            transaction: Optional transaction ID.
            raise_on_error: Raise the store's error when the read fails, instead
                         of answering ``None`` (pass it when ``None`` becomes a 404).

        Returns:
            Dict containing the agent document merged with ``toolsets``,
            ``knowledge``, and ``shareWithOrg``, or ``None`` if the agent does
            not exist or is deleted.
        """
        pass

    @abstractmethod
    async def check_agent_permission(
        self, agent_id: str, user_id: str, org_id: str, transaction: str | None = None, *, raise_on_error: bool = False
    ) -> dict | None:
        """
        Lightweight permission check: returns the caller's access rights on an
        agent without fetching toolsets or knowledge.

        This method skips the expensive toolset/knowledge joins and is suitable
        for endpoints that only need to verify access (e.g. middleware guards,
        pre-flight checks).

        Returns None if the agent does not exist, is deleted, or the user has
        no access (individual or org).

        Args:
            agent_id: The agent key / ID.
            user_id:  The internal user key (_key in ArangoDB, id in Neo4j).
            org_id:   The organisation key.
            transaction: Optional transaction ID; a check before a write in a
                         transaction reads the grants as that transaction sees them.
            raise_on_error: Raise the store's error when the read fails, instead
                         of answering ``None`` ("no access").

        Returns:
            Dict with keys ``{user_role, can_edit, can_delete, can_share,
            can_view, access_type}`` on success, or ``None`` if the user has
            no access.
        """
        pass

    @abstractmethod
    async def get_agents_by_web_search_provider(
        self, org_id: str, provider: str
    ) -> list[dict]:
        """
        Find all agents in the organisation that use a specific web search provider.

        Scoped via ORG-type permission edges (i.e. agents shared with the org).

        Args:
            org_id:   The organisation key.
            provider: The web search provider type (e.g. ``"serper"``, ``"tavily"``, ``"exa"``).

        Returns:
            List of dicts with ``{name, _key, creatorName}`` for each matching
            agent.  Returns an empty list when no agents match.

        Raises:
            Exception: the store's error when it cannot be read. Deletes are
            refused on this answer, so a failure must never read as no agents.
        """
        pass

    @abstractmethod
    async def get_agents_by_model_key(
        self, org_id: str, model_key: str
    ) -> list[dict]:
        """
        Find all agents in the organisation that use a specific AI model.

        Agents store models in a ``models`` array as either ``"{modelKey}"`` or
        ``"{modelKey}_{modelName}"``; both forms are matched.

        Scoped to the organisation via the same BELONGS_TO + permission edge
        skeleton used by ``get_agents_by_web_search_provider``.

        Args:
            org_id:    The organisation key.
            model_key: The model key to match (e.g. a UUID assigned at create time).

        Returns:
            List of dicts with ``{name, _key, creatorName}`` for each matching
            agent.  Returns an empty list when no agents match.

        Raises:
            Exception: the store's error when it cannot be read. Deletes are
            refused on this answer, so a failure must never read as no agents.
        """
        pass

    @abstractmethod
    async def validate_folder_for_upload(
        self,
        kb_id: str,
        folder_id: str,
        user_id: str,
        org_id: str,
    ) -> dict:
        """
        Validate that a folder exists and belongs to the KB, and that the user
        has write access, before accepting an upload request.

        Args:
            kb_id:     Knowledge base ID.
            folder_id: Folder ID to validate.
            user_id:   Requesting user's external ID.
            org_id:    Organization ID.

        Returns:
            Dict with ``valid: True`` and context on success, or
            ``valid: False, success: False, code: <4xx|5xx>, reason: <str>``
            on failure.
        """
        pass

    async def backfill_app_org_ids(self) -> dict:
        """Give every App without an ``orgId`` the id of the one organization
        linked to it, so the org filters on Apps keep connectors created before
        Apps carried one. The account of its creator (``createdBy``) must not say
        otherwise: when it is in other organizations only, the App is marked as
        nobody's (``NOBODYS_ORG``). One that several organizations link gets the id
        of the only one of them its creator has an account in, or is left alone.
        One that none links gets the only organization there has ever been (no
        other of our own, active or not, and none that a person or App names),
        when its creator has an account there.
        Returns ``{"backfilled": n, "ambiguous": m, "unowned": [app ids],
        "unchecked": [app ids]}``: the ``m`` Apps with no certain owner, and those
        given to the one that links them whose creator has no account."""
        raise NotImplementedError

    async def relink_classified_departments(self, org_id: str, batch_size: int = 500) -> dict:
        """Write the ``belongsToDepartment`` edges the org's classified records lack, from the department names their current
        revision's classification kept, for records classified while the org had no departments. Returns ``{"linked": n, "pending": m}``:
        ``pending`` counts the edges it wrote whose record is being classified again, which a later call settles; the relink is
        complete when it is zero.
        Only PostgreSQL ever classified without them (it seeded none before ``app.services.graph_db.departments``); the
        other stores seed them in ``ensure_schema``, so their callers catch NotImplementedError and skip."""
        raise NotImplementedError

    async def split_link_edges(self, batch_size: int = 1000) -> dict:
        """Move link edges off the hierarchy edge type. Returns
        ``{"migrated": n}``."""
        raise NotImplementedError

    async def backfill_hierarchy(self, batch_size: int = 1000) -> dict:
        """Write the hierarchy edges an older graph lacks and a sync writes today:
        from the App to a collection root item, from the parent group (or App) to
        a group, from the group to a record with no parent record, a nested
        record's inheritance from its parent record where it inherited from its
        group, and from the group to a record nested under a record of another
        group (it keeps inheriting from its own group, so it hangs off that group
        as well). Only adds edges, never a grant, and never an App inheritance
        edge (whether a group inherits from its App is not recorded).
        Returns ``{"added": {shape: n}}``; raises if anything is left."""
        raise NotImplementedError

    async def drop_redundant_group_edges(self, batch_size: int = 1000) -> dict:
        """Delete a nested record's inheritance edge to its own group and the
        group's hierarchy edge to it, where the record inherits from a parent
        record of that group. A sync deletes both when it rewrites such a record
        (``link_record_to_group(inherit=False, browse_root=False)``); an older
        build left them, so the record kept its group's audience past the parent
        and was listed under the group as well. Only a non-placeholder, live
        parent counts, and the record's membership in the group stays.
        Returns ``{"removed": n}``; raises if anything is left."""
        raise NotImplementedError

    async def remove_dangling_team_edges(self, batch_size: int = 1000) -> dict:
        """Delete every edge that starts or ends at a team that no longer exists.
        An older team delete removed the team document and only the member edges,
        so the team's grants stayed behind. Only a backend that can keep an edge
        without its vertex implements this. Returns ``{"removed": n, "by_collection":
        {name: n}}``."""
        raise NotImplementedError

    async def normalize_folder_mime_types(self, batch_size: int = 1000) -> dict:
        """Write ``MimeTypes.FOLDER`` on every folder record (its File type node
        says ``isFile = false``) that carries another mimeType. Returns
        ``{"normalized": n}``, and raises if any is left, so a partial run is
        retried. Records whose File says they are files are never touched."""
        raise NotImplementedError

    async def stamp_kh_listing_state(self, batch_size: int = 5000) -> dict:
        """Write the derived state the knowledge hub listing reads (sort name,
        flag and tree labels) on every record and group written before the write
        paths kept it. Returns ``{"stamped": n}``; raises if any node is left
        disagreeing with its properties and edges. Only Neo4j keeps this state;
        the listing reads it once ``KH_LISTING_STATE_FLAG`` is set."""
        raise NotImplementedError

    async def stamp_kh_children_order(self, batch_size: int = 5000) -> dict:
        """Write, on every hierarchy edge written before the write paths kept it, the child's place in its parent's name order, so a browse
        of a very wide node reads a page of its children in order instead of every child. Returns ``{"stamped": n}``; raises if any edge is
        left disagreeing with its child. Only Neo4j keeps this; its browse reads it once ``KH_CHILDREN_ORDER_FLAG`` is set."""
        raise NotImplementedError

    # Knowledge hub scopes: the global listing read from precomputed per-connector scopes, behind the
    # ENABLE_KH_SCOPE_LISTING flag. Only Neo4j keeps them; elsewhere these do nothing and the listing always
    # runs its full query.
    # True for a backend whose connector page reads its own connector's grants when
    # handed ``user_key`` and no grants, and reports them through ``grants_out``
    # (a dict it fills as ``{app_id: granted ids}``): the global listing then lets
    # every connector's page read its grants beside the others.
    kh_grants_per_connector = False
    # Record rows (``app.modules.record_rows``) answer "too broad" past this many readable documents: the most this
    # store checks within the rows deadline today.
    record_rows_max = 25_000

    async def kh_pages_read_grants(self, user_key: str, org_id: str, gated_app_ids: list[str]) -> bool:
        """For a backend with ``kh_grants_per_connector``: whether this listing's pages read the grants themselves (True), or are given them, read once for all
        (False: ``get_knowledge_hub_access_v3``), because a page could only read them as that read does, once per connector."""
        return True

    # Whether this backend's connector page takes ``exact_total`` now (PostgreSQL, with the Labs flag ENABLE_KH_EXACT_TOTALS): its total then counts the rows of the listing past the cap, for a bounded time, where it is otherwise a
    # lower bound as soon as counting on would make the page wait. It can still end as a lower bound: the caller reads ``totalCapped``.
    async def kh_exact_totals(self) -> bool:
        return False

    # Rows one read of the rows before a numbered page may take (``KnowledgeHubService._walk_pages``); 0 is a page's worth, a read per page. Raised by a backend
    # whose connector page costs about the same for a large window as for one page: its cost is per read, not per row (and whose memory does not grow with it).
    kh_skip_rows = 0

    # Every node, a collection (connector name KB) item too, is dated by its own date when it has one, else when it was added.
    # This says how a stored value that is not a number reads: as 0 (True: Neo4j, ArangoDB) or as missing, which no bound
    # admits (False). A tool that lists records beside the hub (the turn's selection) dates them the same way, so the two never
    # disagree on the same store.
    kh_dates_non_numbers_as_zero = True

    @property
    def kh_browse_skip_rows(self) -> int:
        """``kh_skip_rows`` for a browse below a start (``flatten=False``), for a backend whose browse page costs otherwise than its flatten."""
        return self.kh_skip_rows

    async def get_knowledge_hub_warm_samples(self) -> list[dict[str, str | None]]:
        """Samples for warming the listing statements' plans, in order of preference, at most one per App: each a user
        and an App, record group and record that user can browse (``userId``, ``orgId``, ``appId``, ``groupId``,
        ``recordId``); a collection's ``groupId`` is None and its record lies directly under the App. Empty when the
        backend has no use for it. The caller drops a sample whose App the user has
        switched off (demo data), which only it can read."""
        return []

    async def kh_warm_flat_reads(self, user_key: str, app_id: str) -> None:
        """Run once, off the request path, the reads of a user's grants in one App that a flat listing or search starts
        with (one from the App, one from a folder or record group below it), so that their plans are made before a person
        asks: no browse runs them, and the listing itself walks the whole connector, too much to run as a warm-up. Called
        with the App's org bound. Nothing for a backend with no plan cache to keep. Raises what the reads raise."""

    async def kh_refresh_plans(self, max_age: float | None = None) -> int:
        """Plan again, off the request path, the listing statements in use whose cached plan is older than ``max_age``;
        how many were planned. 0 for a backend with no plan cache to keep."""
        return 0

    async def kh_warm_classes(self) -> int:
        """Build, off the request path, what the bound org's listings keep per connector between requests, so that no person's page builds it; how many connectors
        it holds that for afterwards. 0 for a backend that keeps nothing of the kind."""
        return 0

    async def kh_scope_enabled(self) -> bool:
        return False

    async def kh_scope_mark_stale(self, connector_id: str) -> int | None:
        """A sync of this connector is about to write: stop listing it from scopes until it is re-stamped.
        Returns the generation the sync owns, for ``kh_scope_sync_ended``."""
        return None

    async def kh_scope_sync_ended(self, connector_id: str, generation: int | None = None) -> None:
        """The writer that owns ``generation`` is done."""

    async def transaction_timeout_seconds(self) -> float:
        """How long one transaction may run on this store before it is cancelled, in seconds; 0 when it is not known. A job that
        writes a large page in one transaction chunks it by this and the measured time per row (``services/graph_db/page_budget.py``)."""
        return 0.0

    def deterministic_edge_key(self, from_ref: str, to_ref: str, kind: str) -> str | None:
        """A primary key for the edge ``from_ref -> to_ref`` of ``kind``, the same for every writer, or None when the store needs
        none (it merges on the edge's ends). A store whose edge write is an UPSERT that two writers can both miss in uses it so that
        the second insert collides on the primary key and its transaction is retried, with no index over existing data."""
        return None

    async def ensure_record_group_walk_index(self) -> None:
        """Build, for the length of a one-time walk of a record group's records by key, the index that makes each page a seek (a store whose
        keyset page needs none does nothing). The job drops it with ``drop_record_group_walk_index`` when it is finished, so the index is no
        permanent cost of writing records."""

    async def drop_record_group_walk_index(self) -> None:
        """Drop what ``ensure_record_group_walk_index`` built; nothing to drop is not an error."""

    async def transaction_memory_cap(self) -> int:
        """The most memory one transaction may hold on this store, in bytes; 0 when it reports none. A job that pages through a
        large graph derives its page from this and the process's own budget (``services/graph_db/page_budget.py``) instead of a fixed number."""
        return 0

    async def kh_scope_mark_changed(self, connector_id: str) -> None:
        """A write outside a sync changed the tree: stop listing it from scopes until it is re-stamped."""

    async def kh_scope_forget(self, connector_id: str) -> None:
        """The connector is gone: drop its scopes."""

    async def kh_scope_stamp(self, connector_id: str) -> dict:
        return {"connector": connector_id, "stamped": False, "reason": "not supported by this backend"}

    async def kh_scope_reset_syncing(self) -> None:
        """At startup, before any sync: clear marks a crash left behind."""

    async def kh_scope_restamp_stale(self, org_id: str) -> list:
        return []

    async def check_access(
        self,
        user_key: str,
        org_id: str,
        *,
        node_ids: Iterable[str] = (),
        virtual_record_ids: Iterable[str] = (),
        indexed_only: bool = False,
        connector_ids: frozenset[str] | None = None,
        scopes: Iterable[RowScope] = (),
        access: dict[str, Any] | None = None,
        transaction: str | None = None,
        timeout: float | None = None,
    ) -> AccessCheck:
        """The batch access check: which of these nodes and virtual record ids
        the user may access. Every permission decision goes through it.

        A node is accessible exactly when the knowledge-hub global flatten would
        list it, except that ``hideChildren`` does not hide, only
        PARENT_CHILD/ATTACHMENT edges are hierarchy, the node's ``orgId``
        must be ``org_id``, and deleted nodes never are. A placeholder asked by
        node id is, when the same walk would admit a real record: browsing and
        navigate open a stub so the nodes under it stay reachable. A placeholder
        reached only by virtual record id is not, so a search citation never
        lands on a stub. A virtual record id is accessible when any record
        carrying it is; the record to cite is the smallest accessible record id,
        so the answer is deterministic.

        Args:
            user_key: The user's graph key (``User.id``), not ``userId``. Empty,
                with no ``access``, means no identity: nothing is accessible.
            org_id: The request's organization.
            node_ids: Record, RecordGroup or App ids; duplicates and unknown ids
                are fine.
            virtual_record_ids: Virtual record ids, e.g. search hits.
            indexed_only: Cite only a record that has finished indexing (search).
            connector_ids: Cite only a record of these connectors (a search's
                scope: vector membership is unioned per virtual record id, so a
                hit can come from an out-of-scope copy). An empty set cites
                nothing; None does not narrow. Neither filter narrows node ids.
            scopes: Cite only a record every one of these admits (a selection
                below app level, and an agent's or project's allow-list). Like
                ``connector_ids`` they do not narrow ``node_ids``; the asked
                nodes they admit are reported apart, in ``node_ids_in_scope``.
            access: ``get_knowledge_hub_access_v3`` for this user, when the caller
                already holds it; computed otherwise.
            transaction: Optional transaction ID.
            timeout: Seconds each statement of the check (the user's grants
                and the rows) may run, on the server and in the client's wait
                for it; ``ACCESS_CHECK_READ_TIMEOUT_SECONDS`` behind a read.
                None keeps the backend's own limits. Inside an explicit
                transaction the transaction's own limit applies.

        Raises:
            PermissionVerificationUnavailableError: the graph could not answer.
                Never an empty result instead, which is what total denial looks
                like; each caller decides how to fail.
            NotImplementedError: the backend has no batch check (it implements
                no ``_kh_v3_accessible_rows``). Not defaulted to an answer: a
                backend without it must fail loudly rather than deny or admit
                everything.
        """
        scopes = tuple(scopes)
        asked_nodes = set(node_ids)
        # An empty scope cites nothing, so its virtual record ids need no query.
        asked_vrids = set(virtual_record_ids) if connector_ids != frozenset() else set()
        if not (asked_nodes or asked_vrids) or (not user_key and access is None):
            return AccessCheck()
        try:
            rows = await self._kh_v3_accessible_rows(
                user_key, org_id, list(asked_nodes), list(asked_vrids),
                access=access, transaction=transaction,
                # Passed only when set, so a backend written before the limit still answers the rest.
                **({"timeout": timeout} if timeout is not None else {}),
            )
            # Inside the same guard: a chat that can't be asked, or an edition's ancestor read that fails, is a check that could not answer.
            asked_rows = rows
            rows, undecided = await without_closed_chat_files(self, user_key, org_id, rows, transaction, timeout=timeout)
            rows = await with_ancestors(self, org_id, rows, scopes)
        except NotImplementedError:
            raise
        except Exception as exc:
            if not error_class.chain_stamped(exc):  # a client failure already wrote db.query.failed
                self.logger.log(
                    error_class.level_for(error_class.classify_error(exc)),
                    "check_access failed for %d nodes and %d vrids: %s",
                    len(asked_nodes), len(asked_vrids), type(exc).__name__,
                )
            raise PermissionVerificationUnavailableError() from exc
        records_by_vrid: dict[str, str] = {}
        for row in rows:
            vrid, record_id = row.get("vrid"), row.get("id")
            if vrid not in asked_vrids or not record_id or row.get("isPlaceholder"):
                continue
            # An edited record queued again keeps serving its previous indexed copy.
            if indexed_only and not is_searchable_record(row):
                continue
            if connector_ids is not None and row.get("connectorId") not in connector_ids:
                continue
            if not all(scope.admits(row) for scope in scopes):
                continue
            keep_smallest(records_by_vrid, vrid, record_id)
        accessible_nodes = [row for row in rows if row.get("id") in asked_nodes]
        undecided_vrids = {row["vrid"] for row in asked_rows if row["id"] in undecided and row.get("vrid") in asked_vrids}
        return AccessCheck(
            node_ids=frozenset(row["id"] for row in accessible_nodes),
            records_by_vrid=records_by_vrid,
            node_ids_in_scope=frozenset(
                row["id"] for row in accessible_nodes
                if all(scope.admits(row) for scope in scopes)
            ),
            placeholder_ids=frozenset(
                row["id"] for row in accessible_nodes if row.get("isPlaceholder")
            ),
            names={row["id"]: row.get("name") or "" for row in accessible_nodes},
            undecided=(undecided & asked_nodes) | (undecided_vrids - records_by_vrid.keys()),
        )

    async def _ref_link_rows(self, doc_ids: list[str], org_id: str | None = None) -> list[dict[str, Any]]:
        """Rows ``{docId, recordId, kind, origin, connectorName, connectorId}`` naming any of ``doc_ids``; with ``org_id``,
        only rows of that org's records and files (or of ones that name no org).

        ``kind`` is ``externalRecordId`` (a record) or ``files.path`` (a file whose path is ``storage://<id>``).
        Any org, live or trashed: "linked" is global; only readability is org-scoped. PostgreSQL reads the caller's org only (row-level
        security), which answers the same for every document the caller's org holds in storage: another org cannot link it. The cap is per document
        (``REF_LINKS_PER_DOC`` rows, platform upload links first), never over the whole call: a document that many
        other documents' links crowd out would otherwise look unlinked, and its uploader would pass on the initiator check.
        """
        raise NotImplementedError

    async def get_linked_document_ids(self, doc_ids: list[str], *, org_id: str | None = None) -> set[str]:
        """The storage document ids among ``doc_ids`` that any record or file of ``org_id`` names, live or trashed (a
        record or file that names no org counts, so a gap in the data keeps a document rather than lose it).

        Raises when the graph cannot answer: a caller deleting what is not linked must not read a failure as "unlinked".
        Call it bound to the documents' org (PostgreSQL reads that org's links only).
        """
        ids = sorted({d for d in doc_ids if d})
        if not ids:
            return set()
        rows = await self._ref_link_rows(ids, org_id)
        return {r["docId"] for r in rows if r.get("docId")}

    async def _ref_access_hint(self, user_key: str, org_id: str, connector_ids: set[str]) -> dict[str, Any] | None:
        """``access`` for ``check_access`` when the linking records sit in one connector (a probe instead of resolving
        every grant of the user); None means "let ``check_access`` resolve it"."""
        return None

    async def get_ref_access(self, user_id: str, org_id: str, doc_ids: Iterable[str]) -> RefAccess:
        """Which storage documents ``user_id`` may inline into a pushed record.

        A document is *linked* when any record or file names it. It is *readable* when the caller can read a record
        that the platform itself linked to it: a record with ``origin = UPLOAD`` in the knowledge-base connector whose
        ``externalRecordId`` is the document id. Links a connector or a client reported (``files.path``, a connector's
        ``externalRecordId``) make a document linked, never readable through them. One ``check_access`` call decides all
        of them. Raises ``PermissionVerificationUnavailableError`` when the graph cannot answer (never a denial).
        """
        ids = sorted(set(doc_ids))
        if not ids:
            return RefAccess()
        try:
            user = await self.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id)
            user_key = (user or {}).get("id") or (user or {}).get("_key") or ""
            rows = await self._ref_link_rows(ids)
        except NotImplementedError:
            raise
        except Exception as exc:
            raise PermissionVerificationUnavailableError() from exc
        linked = {r["docId"] for r in rows if r.get("docId")}
        by_doc: dict[str, list[dict[str, Any]]] = {}
        for r in sorted(rows, key=lambda r: str(r.get("recordId"))):
            if (r.get("kind") == "externalRecordId" and r.get("origin") == OriginTypes.UPLOAD.value
                    and r.get("connectorName") == Connectors.KNOWLEDGE_BASE.value and r.get("recordId")):
                by_doc.setdefault(r["docId"], []).append(r)
        chosen: list[dict[str, Any]] = []
        for doc in ids:
            chosen.extend(by_doc.get(doc, [])[:REF_LINKS_PER_DOC])
        chosen = chosen[:REF_LINKS_PER_CALL]
        if not chosen or not user_key:
            return RefAccess(frozenset(linked), frozenset())
        connectors = {r.get("connectorId") for r in chosen if r.get("connectorId")}
        try:
            access = await self._ref_access_hint(user_key, org_id, connectors) if len(connectors) == 1 else None
        except Exception as exc:
            raise PermissionVerificationUnavailableError() from exc
        check = await self.check_access(user_key, org_id, node_ids=[r["recordId"] for r in chosen], access=access)
        allowed = check.node_ids - check.placeholder_ids
        return RefAccess(frozenset(linked), frozenset(r["docId"] for r in chosen if r["recordId"] in allowed))

    async def _kh_v3_child_ids(
        self, parent_ids: list[str], org_id: str, skip: int, limit: int, transaction: str | None,
    ) -> dict[str, list[str]]:
        """Each record's live hierarchy children of ``org_id`` by id, ``limit`` from ``skip``."""
        raise NotImplementedError

    async def _with_readable_children(
        self, items: list[dict[str, Any]], user_key: str, org_id: str, transaction: str | None,
    ) -> list[dict[str, Any]]:
        """Set each item's ``hasChildren``: true only for a child the user may open (a bare
        "has a child" tells a viewer about ones they cannot read). Children are read in pages,
        batch-checked, and an item stops at its first readable one."""
        pending = {item["id"]: item for item in items}
        for item in items:
            item["hasChildren"] = False
        skip, page = 0, 500
        while pending:
            kids = await self._kh_v3_child_ids(list(pending), org_id, skip, page, transaction)
            asked = {c for ids in kids.values() for c in ids}
            readable = (
                (await self.check_access(user_key, org_id, node_ids=asked, transaction=transaction)).node_ids
                if asked else frozenset()
            )
            for pid, ids in kids.items():
                if any(c in readable for c in ids):
                    pending.pop(pid).update(hasChildren=True)
                elif len(ids) < page:
                    pending.pop(pid)
            pending = {pid: item for pid, item in pending.items() if kids.get(pid)}
            skip += page
        return items

    async def _kh_v3_accessible_rows(
        self,
        user_key: str,
        org_id: str,
        node_ids: list[str],
        virtual_record_ids: list[str],
        *,
        access: dict[str, Any] | None,
        transaction: str | None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """The rows ``check_access`` decides from: one per accessible node among
        the asked ids and the records carrying the asked virtual record ids, as
        ``{id, name, vrid, connectorId, indexingStatus, isInternal, isPlaceholder, groupIds}``
        (``groupIds``: the record groups a record belongs to), and ``chatFile``, true for a chat attachment or an artifact
        outside every App: a grant on one may be a chat's, which only a caller that asks the chat
        (``without_closed_chat_files``) may count. ``isPlaceholder``
        is true only for a stub the walk admitted because its id was asked.
        ``timeout`` is ``check_access``'s limit per statement, the grants read
        included when ``access`` is not given."""
        raise NotImplementedError

    async def get_selection_nodes(
        self,
        org_id: str,
        *,
        group_ids: list[str],
        record_ids: list[str],
        exact_record_ids: list[str],
        limit: int,
    ) -> dict[str, list[dict[str, Any]]]:
        """What a selection below app level covers, read from the hierarchy alone.

        ``groups``: the record groups in ``group_ids`` and every group nested
        under them, as ``{id, connectorId}``. ``records``: the records in
        ``record_ids`` with everything under them (PARENT_CHILD/ATTACHMENT,
        up to ``ACCESS_WALK_MAX_DEPTH`` hops) and the records in
        ``exact_record_ids`` alone, as ``{id, vrid, connectorId}``. A folder
        is a record without content: it is returned with ``vrid`` None.

        No permissions are applied: ``check_access`` decides every hit. Only
        live nodes of ``org_id`` are returned, so an id of another org, of a
        deleted node or of the wrong kind contributes nothing. Each list holds
        at most ``limit + 1`` entries, so the caller can tell a selection that
        is over the limit from one that is at it. ``truncated`` is true when the
        walk stopped before it could tell (the caller treats that as over).
        """
        raise NotImplementedError

    # A name search over a whole connector starts from the nodes whose name
    # matches and walks up from each, instead of listing every visible node and
    # filtering last. Past this many matches in the org (counted before access
    # is decided) it is not selective, and the full listing is the cheaper way
    # to the same rows.
    _KH_NAME_FIRST_MAX = 20000
    # A name search inside a group or folder does the same, over the names of its
    # connector, once this many nodes hang below it. Under that the walk down is
    # the cheaper one: it reads the few nodes there are, not the connector's names.
    _KH_NAME_FIRST_MIN_BELOW = 5000
    # And only with this many nodes below it for each match. A match costs a walk
    # over every hop above it, wherever in the connector it lies; a node below the
    # start costs the walk down one hop.
    _KH_NAME_FIRST_BELOW_PER_MATCH = 8

    # A filter on what a node is or holds: a placeholder stub has no content, so
    # it never matches one.
    _KH_CONTENT_FILTERS = (
        "search_query", "node_types", "record_types", "indexing_status",
        "created_at", "updated_at", "size", "origins", "author_ids", "modifier_ids",
    )

    @classmethod
    def _kh_lists_placeholders(cls, *, flatten: bool, filters: dict[str, Any] | None) -> bool:
        """Whether a listing shows placeholder stubs. Browsing does: a stub holds
        the place of a parent the sync did not read (filtered out, or out of
        scope), and dropping it would hide every readable node below it. A flatten
        or a content filter returns results, and a stub is never one."""
        return not flatten and not any((filters or {}).get(key) for key in cls._KH_CONTENT_FILTERS)

    def _kh_v3_empty_page(
        self,
        start_id: str | None,
        *,
        include_scope: bool,
        include_total: bool,
        admitted: bool,
    ) -> dict[str, Any]:
        scope = None
        if include_scope:
            scope = (
                {"admitted": False, "nodeId": start_id}
                if not admitted
                else browse_scope(start_id or "", admitted=True, nodes=[], edges=[])
            )
        return {
            "rows": [],
            "hasMore": False,
            "total": 0 if include_total else None,
            "counts": {} if include_total else None,
            "scope": scope,
        }

    async def _kh_v3_page_result(
        self,
        payload: dict[str, Any],
        *,
        limit: int,
        direction: str,
        include_total: bool,
        include_scope: bool,
        scoped_start: bool,
        start_id: str,
        app_id: str,
        via_parent_id: str | None,
        transaction: str | None,
        org_id: str = "",
        access: dict[str, Any] | None = None,
        listed_under: str | None = None,
        name_parents: bool = True,
    ) -> dict[str, Any]:
        """A page from a backend's ``payload``: ``rows`` (up to ``limit + 1``,
        nearest the boundary first when paging back), ``total`` and the per-type
        counts, and the breadcrumb graph of a scoped start. ``listed_under`` is
        the node whose direct children these are (None for a flatten). Without
        ``name_parents`` the rows keep their ``parentOptions`` for the caller to
        name (``name_knowledge_hub_parents``)."""
        page = list(payload.get("rows") or [])
        has_more = len(page) > limit
        page = page[:limit]
        if direction == "prev":
            page.reverse()
        await self._kh_v3_settle_held_arrows(page, app_id=app_id, org_id=org_id, access=access, transaction=transaction, listed_under=listed_under)
        if name_parents:
            await self._kh_v3_name_parents(
                page, org_id=org_id, apps={app_id}, access=access, listed_under=listed_under,
                transaction=transaction,
            )
        total = None
        counts = None
        if include_total:
            total = payload.get("total") or 0
            counts = {
                "record": payload.get("nRecord") or 0,
                "folder": payload.get("nFolder") or 0,
                "recordGroup": payload.get("nGroup") or 0,
            }
            counts = {key: value for key, value in counts.items() if value}
        scope_out = None
        if include_scope:
            if scoped_start:
                scope_out = browse_scope(
                    start_id, admitted=True,
                    nodes=payload.get("crumbNodes") or [],
                    edges=payload.get("crumbEdges") or [],
                    via_parent_id=via_parent_id,
                )
            else:
                scope_out = await (
                    self._kh_v3_shared(("app-scope", app_id, via_parent_id),
                                       lambda: self._kh_v3_app_scope(app_id, via_parent_id, None))
                    if transaction is None else self._kh_v3_app_scope(app_id, via_parent_id, transaction)
                )
        return {
            "rows": page,
            "hasMore": has_more,
            "total": total,
            "counts": counts,
            "scope": scope_out,
        }

    async def _kh_v3_settle_held_arrows(
        self, page: list[dict[str, Any]], *, app_id: str, org_id: str, access: dict[str, Any] | None, transaction: str | None,
        listed_under: str | None = None,
    ) -> None:
        """A row's arrow is on only where opening the row lists something, which the queries cannot say alone:

        * a group the viewer holds a granted record in (``khHeld``) lists it only if it is a chain-top: asked of the chain-top walk a browse of the
          group runs;
        * a row the walk from the App does not reach and the page's declared scope does not hold (``khFromApp`` false: a seed, a chain-top)
          opens only if the batch check admits it, as the start of its own browse is admitted (a browse of a start it refuses lists nothing):
          asked of the same check;
        * a row whose rules select no child (``khKids``: its children they leave undecided) lists one when the check admits it: asked of the
          same check, and for a row of the point above only once the row itself is admitted.
        """
        asked = [row for row in page if row.pop("khHeld", False) and not row.get("hasChildren") and row.get("nodeType") == "recordGroup"]
        # A stub is listed only where opening it lists something, so it is not asked again.
        unreached = [row for row in page if not row.pop("khFromApp", True) and not row.get("isPlaceholder")]
        # A browse row's hierarchy children of the App (no stub), read only for a row whose rules select no child.
        kids = {row["id"]: row.pop("khKids", None) or [] for row in page}
        if access is None:
            return

        for row, lists in zip(asked, await asyncio.gather(
                *(self._kh_v3_lists_a_chain_top(app_id, org_id, r["id"], access, transaction) for r in asked)), strict=True):
            row["hasChildren"] = lists
        # A row with no child the rules select still has an arrow when the check admits one of its children (a second parent's walk, an App
        # member, below a seed): the browse of the row lists it (`_kh_v3_undecided`). A row the walk does not reach has an arrow only if the
        # check admits the row as well. Only the rows whose answer is open are asked: one check, and a second for the children of an unreached
        # row the first one admits.
        bare = [row for row in page if not row.get("hasChildren") and row.get("nodeType") != "app" and kids[row["id"]]] if listed_under is not None else []
        unreached = [row for row in unreached if row.get("hasChildren") or kids[row["id"]]]
        closed = {row["id"] for row in unreached}
        admitted = await self._kh_v3_admitted(
            closed | {k for row in bare if row["id"] not in closed for k in kids[row["id"]]}, org_id=org_id, access=access, transaction=transaction)
        later = {k for row in bare if row["id"] in closed and row["id"] in admitted for k in kids[row["id"]]} - admitted
        if later:
            admitted |= await self._kh_v3_admitted(later, org_id=org_id, access=access, transaction=transaction)
        for row in unreached:
            row["hasChildren"] = bool(row.get("hasChildren")) and row["id"] in admitted
        for row in bare:
            row["hasChildren"] = (row["id"] not in closed or row["id"] in admitted) and any(k in admitted for k in kids[row["id"]])

    async def name_knowledge_hub_parents(
        self,
        rows: list[dict[str, Any]],
        org_id: str,
        access: dict[str, Any],
        *,
        transaction: str | None = None,
        user_key: str | None = None,
    ) -> None:
        """Name the parent of rows merged from several connector pages asked for
        with ``name_parents=False``: one batch check for the whole page.
        ``user_key`` is the viewer, for a backend whose check can read their
        grants itself when ``access`` lacks some (pages that did not report them)."""
        await self._kh_v3_name_parents(
            rows, org_id=org_id, apps=set(access.get("gated_app_ids") or ()), access=access,
            listed_under=None, transaction=transaction,
        )

    async def _kh_v3_name_parents(
        self,
        rows: list[dict[str, Any]],
        *,
        org_id: str,
        apps: set[str],
        access: dict[str, Any] | None,
        listed_under: str | None,
        transaction: str | None,
    ) -> None:
        """The parent each row names, from its hierarchy parents, its own record
        groups and the App (``parentOptions``, dropped here): the node it is
        listed under when browsing; otherwise the first one the user can access,
        a real record or group before an internal one such as Shared with Me,
        then its own group (a chain-top), and the App only when no other is
        reachable. Never a parent the user cannot access: its name would
        disclose it.
        ``apps`` are the Apps the user is gated into, named without asking."""
        def ranked(row: dict[str, Any]) -> list[dict[str, Any]]:
            # A group that is both a hierarchy parent and an own group ranks as the parent.
            by_id: dict[str, dict[str, Any]] = {}
            for o in row.get("parentOptions") or []:
                if o and o.get("id") and (o["id"] not in by_id or by_id[o["id"]].get("ownGroup")):
                    by_id[o["id"]] = o
            options = sorted(by_id.values(), key=lambda o: o["id"])
            under = [o for o in options if o["id"] == listed_under]
            nested = [o for o in options if o.get("nodeType") != "app" and not o.get("ownGroup")]
            real = [o for o in nested if not o.get("isInternal")]
            internal = [o for o in nested if o.get("isInternal")]
            own = [o for o in options if o.get("ownGroup") and o.get("nodeType") != "app"]
            app_options = [o for o in options if o.get("nodeType") == "app"]
            return under + real + internal + own + app_options

        def known(option: dict[str, Any]) -> bool:
            return option["id"] == listed_under or (option.get("nodeType") == "app" and option["id"] in apps)

        rows = [row for row in rows if "parentOptions" in row]
        unknown: set[str] = set()
        for row in rows:
            for option in ranked(row):
                if known(option):
                    break
                unknown.add(option["id"])
        admitted = (await self.check_access(
            "", org_id, node_ids=unknown, access=access, transaction=transaction,
        )).node_ids if unknown and access is not None else frozenset()
        for row in rows:
            options = ranked(row)
            row.pop("parentOptions")
            chosen = next((o for o in options if known(o) or o["id"] in admitted), None)
            if chosen is not None:
                row.update(
                    parentId=chosen["id"], parentName=chosen.get("name"),
                    parentType=chosen.get("nodeType"), parentIsInternal=bool(chosen.get("isInternal")),
                )

    async def _kh_v3_app_scope(
        self, app_id: str, via_parent_id: str | None, transaction: str | None,
    ) -> dict[str, Any]:
        # A graph error fails the page rather than naming the App "".
        app = await self.get_document(
            app_id, CollectionNames.APPS.value, transaction, raise_on_error=True,
        ) or {}
        return browse_scope(
            app_id, admitted=True,
            nodes=[{
                "id": app_id,
                "name": app.get("name") or "",
                "nodeType": "app",
                "subType": app.get("type"),
                "admitted": True,
                "isInternal": False,
                "ownGroups": [],
            }],
            edges=[],
            via_parent_id=via_parent_id,
        )

    async def get_knowledge_hub_connector_page_v3(
        self,
        app_id: str,
        org_id: str,
        grantee_ids: list[str],
        gated_app_ids: list[str],
        granted_ids: list[str] | None = None,
        limit: int = 50,
        *,
        flatten: bool = True,
        sort_field: str = "name",
        sort_dir: str = "ASC",
        after: dict[str, Any] | None = None,
        direction: str = "next",
        filters: dict[str, Any] | None = None,
        include_total: bool = True,
        start_id: str | None = None,
        start_type: str = "app",
        grants_by_connector: dict[str, list[str]] | None = None,
        include_scope: bool = False,
        via_parent_id: str | None = None,
        transaction: str | None = None,
        name_parents: bool = True,
        user_key: str | None = None,
        max_depth: int = 50,
    ) -> dict[str, Any]:
        """One page of what the user may see under one start node: the App's
        direct children, a folder or group's (``include_scope`` adds the browse
        scope and breadcrumbs), or the whole connector (``flatten`` from the App).
        Returns ``{rows, hasMore, total, counts, scope}``; rows carry their own
        ``sortKey``/``nullRank`` for the partition merge. With neither
        ``granted_ids`` nor ``grants_by_connector``, ``user_key`` has the page read
        the grants of its own connector alone (``get_knowledge_hub_connector_grants``).
        ``max_depth`` bounds a flatten's walk below the start (hops)."""
        raise NotImplementedError

    @staticmethod
    def _kh_v3_require_other_grants(
        app_id: str, gated_app_ids: list[str], granted_ids: list[str] | None,
        grants_by_connector: dict[str, list[str]] | None, user_key: str | None,
    ) -> None:
        """Refuse a page asked with ``granted_ids`` alone while another connector is gated: the walk from the App can pass through
        a node of that connector, whose grant counts, and neither its grants (``grants_by_connector``) nor the user to read them
        (``user_key``) were given. Answering would leave out what such a node opens, with no sign of it."""
        if granted_ids is not None and grants_by_connector is None and not user_key and any(a != app_id for a in gated_app_ids):
            raise ValueError(
                "granted_ids holds one connector's grants and another connector is gated: pass grants_by_connector or user_key")

    async def _kh_v3_page_grants(
        self, app_id: str, org_id: str, gated_app_ids: list[str], granted_ids: list[str] | None,
        grants_by_connector: dict[str, list[str]] | None, user_key: str | None, transaction: str | None,
    ) -> dict[str, list[str]]:
        """The grants of every gated connector, by connector, for a page of ``app_id`` (a source account's inside its own connector
        only, as ``get_knowledge_hub_access_v3`` buckets them): the walk from the App can pass through a node of another, and a grant
        counts on a node of any gated App. An explicit ``granted_ids`` is the App's own bucket; the others are read for ``user_key``."""
        self._kh_v3_require_other_grants(app_id, gated_app_ids, granted_ids, grants_by_connector, user_key)
        if grants_by_connector is not None:
            every = dict(grants_by_connector)
        elif user_key:
            access = await (
                self._kh_v3_shared(("access", user_key, org_id), lambda: self.get_knowledge_hub_access_v3(user_key, org_id))
                if transaction is None else self.get_knowledge_hub_access_v3(user_key, org_id, transaction=transaction))
            every = dict(access["by_connector"])
            if granted_ids is not None:
                every[app_id] = list(granted_ids)
        else:
            every = {app_id: list(granted_ids or [])}
        gated = set(gated_app_ids)
        return {a: list(ids or []) for a, ids in every.items() if a in gated}

    async def _kh_v3_shared(self, key: tuple, compute: Callable[[], Awaitable[_T]]) -> _T:
        """``compute()``, shared by the callers that ask for ``key`` while it runs:
        one click sends the main pane and the sidebar together, and both need the
        same grants and chain-tops. Nothing is kept once it completes, so no answer
        is older than the request that waited for it. Callers must not mutate it.

        It runs under the deadline of the caller that started it. When that deadline
        ends it, a caller with a later one (or none) asks again under its own; a caller
        with an earlier one stops waiting at its own, answered as took too long."""
        running: dict[tuple, tuple[asyncio.Future, float | None]] = self.__dict__.setdefault("_kh_v3_running", {})
        deadline = request_deadline()

        def finished(done: asyncio.Future) -> None:
            if key in running and running[key][0] is done:
                del running[key]

        while True:
            entry = running.get(key)
            if entry is None or entry[0].done():
                task = asyncio.ensure_future(compute())
                running[key] = (task, deadline)
                task.add_done_callback(finished)
                # Shielded: one caller going away must not cancel it for the others.
                return await asyncio.shield(task)
            task, its_deadline = entry
            # Not ``wait_for``: a ``TimeoutError`` of the lookup's own must stay that. ``wait`` leaves the task running.
            done, _ = await asyncio.wait({task}, timeout=None if deadline is None else max(deadline - time.monotonic(), 0))
            if not done:
                raise KnowledgeHubListingBusy(timed_out=True)
            try:
                return task.result()
            except Exception as e:
                busy = listing_busy(e)
                # The database's own limit says the same before that deadline: another run would only meet it again.
                now = time.monotonic()
                ended_by_its_deadline = its_deadline is not None and now >= its_deadline
                outlasts = deadline is None or deadline > now
                if busy is None or not busy.timed_out or not ended_by_its_deadline or not outlasts:
                    raise

    async def _kh_v3_scoped_start_access(
        self,
        start_id: str,
        app_id: str,
        org_id: str,
        grantee_ids: list[str],
        gated_app_ids: list[str],
        grants_by_connector: dict[str, list[str]],
        transaction: str | None,
        probe: dict[str, Any] | None = None,
        cross: list[str] | None = None,
    ) -> tuple[bool, list[str], list[str]]:
        """What the batch check says about a browse start: whether it admits the
        start, which of its ancestors it admits (the breadcrumb of a start the
        walk from the App does not reach), and the declared scope the start lies
        in: the groups under a RECORD_GROUP_LEVEL group it admits. Records
        belonging to those groups are the rest of that scope, as in the check
        and the flatten.
        """
        ancestors, declared = await self._kh_v3_start_lineage(start_id, app_id, transaction)
        access = {
            "grantee_ids": grantee_ids,
            "gated_app_ids": gated_app_ids,
            "by_connector": grants_by_connector,
            # A backend that tests grants from the node instead of a list (Neo4j).
            "probe": probe,
            # The other connectors' grants, tested on their nodes (`grants_by_connector` holds this App's alone).
            "cross": cross,
        }
        admitted = (await self.check_access(
            "", org_id, node_ids=[start_id, *ancestors], access=access, transaction=transaction,
        )).node_ids
        if start_id not in admitted:
            return False, [], []
        # A declaration is a scope only where the check's declared arm reads it: the viewer is granted it or the walk from the App reaches it, not
        # where it is admitted some other way (below a seed), where what hangs under it is not readable through it.
        declared = [d for d in declared if d in admitted]
        # Every grant held: the walk to a declaration can pass through a node of another connector (a backend that lists one connector's
        # grants tests the others' on their nodes, ``cross``).
        granted = list(dict.fromkeys(g for ids in grants_by_connector.values() for g in ids or ()))
        scope = await self._kh_v3_declared_scope(
            declared, app_id, granted, probe, transaction, **({"cross": cross} if cross is not None else {})) if declared else []
        return True, [a for a in ancestors if a in admitted], scope

    async def _kh_v3_declared_scope(
        self, declared: list[str], app_id: str, granted: list[str], probe: dict[str, Any] | None, transaction: str | None,
        cross: list[str] | None = None,
    ) -> list[str]:
        """The scope of these declared groups the check admits, as the check's declared arm reads it: those the viewer is granted or the walk
        from the App reaches (where a group is admitted some other way, below a seed, what hangs under it is not readable through it), and the
        groups under them, group to group, deleted groups cut. ``probe``: grants are tested from the node, as on the rest of the page.
        ``cross``: the other connectors' grants, tested on their nodes along the walk."""
        raise NotImplementedError

    async def _kh_v3_chain_tops(
        self,
        app_id: str,
        org_id: str,
        access: dict[str, Any],
        transaction: str | None,
        *,
        only_group: str | None = None,
        by_groups: list[dict[str, Any]] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """The user's chain-tops in ``app_id`` by the node browse lists them under
        (``kh_chain_tops.place_chain_tops``). Openable means admitted by the batch
        check, against all the user's grantees. ``only_group``
        limits the candidates to records of that group, for browsing it.
        ``by_groups`` is ``_kh_v3_chain_top_groups`` for these grants, when the
        caller already holds it."""
        granted = list((access.get("by_connector") or {}).get(app_id) or [])
        if not granted and not by_groups:
            return {}

        async def admitted(ids: set[str]) -> frozenset[str]:
            return (await self.check_access(
                "", org_id, node_ids=ids, access=access, transaction=transaction,
            )).node_ids if ids else frozenset()

        # Own groups first, in one pass over the grants: they are few, and a node
        # whose own group opens is never listed under the App, so browsing the App
        # never fetches it. A user can hold thousands of grants; most belong to a
        # group they can open.
        if by_groups is None:
            by_groups = await self._kh_v3_chain_top_groups(app_id, org_id, granted, only_group, transaction)
        open_groups = await admitted({g for s in by_groups for g in s["ownGroups"]})
        ids = [
            node_id for s in by_groups
            if only_group is not None or not set(s["ownGroups"]) & open_groups
            for node_id in s["ids"]
        ]
        if not ids:
            return {}
        candidates = [
            c for c in await self._kh_v3_chain_top_candidates(app_id, ids, transaction)
            # A direct child of the App is listed by the walk from it.
            if app_id not in (c.get("parents") or ())
        ]
        if not candidates:
            return {}
        open_parents = await admitted({p for c in candidates for p in c["parents"]})
        tops = [c for c in candidates if not set(c["parents"]) & open_parents]
        if not tops:
            return {}
        # The costly walk runs for the chain-tops only.
        hidden = await self._kh_v3_chain_top_hidden(app_id, [c["id"] for c in tops], transaction)
        tops = [c for c in tops if c["id"] not in hidden]
        return place_chain_tops(tops, open_groups | open_parents, app_id)

    async def _kh_v3_lists_a_chain_top(
        self, app_id: str, org_id: str, group_id: str, access: dict[str, Any], transaction: str | None,
    ) -> bool:
        """Whether a browse of the group ``group_id`` places a chain-top under it (``_kh_v3_chain_tops`` with ``only_group``)."""
        probe = access.get("probe")
        by_groups = await self._kh_v3_chain_top_groups_by_probe(
            app_id, org_id, group_id, probe["grantees"], transaction) if probe else None
        return bool((await self._kh_v3_chain_tops(
            app_id, org_id, access, transaction, only_group=group_id, by_groups=by_groups)).get(group_id))

    async def _kh_v3_chain_top_groups(
        self,
        app_id: str,
        org_id: str,
        granted_ids: list[str],
        only_group: str | None,
        transaction: str | None,
    ) -> list[dict[str, Any]]:
        """The granted nodes of ``app_id`` that could be chain-tops, by their own
        groups, as ``{ownGroups: [ids], ids: [node ids]}``: OPEN, of the request's
        org, not deleted or a placeholder; none in an App that opens everything.
        Own groups are BELONGS_TO groups, or a group's parent groups.
        ``only_group`` keeps the records of that group."""
        raise NotImplementedError

    async def _kh_v3_chain_top_candidates(
        self, app_id: str, node_ids: list[str], transaction: str | None,
    ) -> list[dict[str, Any]]:
        """These nodes as ``{id, handle, parents, ownGroups: [{id, deleted}]}``:
        ``parents`` are their hierarchy parents (the App included)."""
        raise NotImplementedError

    async def _kh_v3_chain_top_hidden(
        self, app_id: str, node_ids: list[str], transaction: str | None,
    ) -> set[str]:
        """Of these nodes, those beneath a group that hides its children."""
        raise NotImplementedError

    async def _kh_v3_start_lineage(
        self, start_id: str, app_id: str, transaction: str | None,
    ) -> tuple[list[str], list[str]]:
        """A browse start's hierarchy ancestors, and the RECORD_GROUP_LEVEL groups
        of ``app_id`` among the start and them."""
        raise NotImplementedError

    # A browse asks the batch check about the children of a node its rules do not select (``undecided``) in the page's order from its boundary,
    # reading ``_KH_UNDECIDED_WINDOW_MAX`` at a time: this many first (all of them when there are no more), then more each time
    # (`_kh_v3_browse_undecided`). A node's arrow and a stub's listing ask about this many, the first by id.
    # shortcut: a row whose only child the check admits lies past the first ``_KH_UNDECIDED_MAX`` by id shows no arrow (PostgreSQL samples
    # ``ARROW_CHILDREN`` the same way); read the frontier in windows too if that shows up.
    _KH_UNDECIDED_MAX = 200
    _KH_UNDECIDED_WINDOW_MAX = 2_000
    # How long a browse keeps asking before it ends the page at the last child it asked about (the next page resumes there), as PostgreSQL's BUDGET_S.
    _KH_UNDECIDED_BUDGET_S = 1.0

    async def _kh_v3_browse_undecided(
        self,
        read: Callable[[list[str], dict[str, Any] | None, int], Awaitable[tuple[dict[str, Any], list[dict[str, Any]]]]],
        *,
        after: dict[str, Any] | None,
        limit: int,
        descending: bool,
        direction: str,
        org_id: str,
        access: dict[str, Any],
        transaction: str | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """A browse page that lists, beside what its rules select, every child they leave undecided that the batch check admits.

        ``read(admitted, edge, n)`` reads the page (``rows``: up to ``limit + 1``, nearest the boundary first) with the ids ``admitted`` listed,
        and the first ``n`` children the rules leave undecided past ``edge`` (``after`` when None) in the page's order, as
        ``{id, sortKey, nullRank}``. Every undecided child up to the last one asked is decided, so the page is exact once ``limit + 1`` of its
        rows lie there. The children in hand are asked about a window at a time (more each time) until that holds, or every one is asked, or the
        budget is spent; the page is read again only to list what the check admitted, or for the next children once those in hand run out.
        Returns the payload and the last child asked when some were left unasked (None when none was), which `_kh_v3_end_at` ends the page at."""
        most = self._KH_UNDECIDED_WINDOW_MAX
        admitted: list[str] = []
        fresh: list[dict[str, Any]] = []      # admitted since the page was last read

        def decided(cut: dict[str, Any]) -> bool:
            listed = [r for r in payload.get("rows") or [] if not self._kh_v3_past(r, cut, descending=descending, direction=direction)]
            return len(listed) + len(fresh) > limit

        payload, left = await read(admitted, after, most + 1)
        beyond, left = len(left) > most, left[:most]
        window, t0, cut = self._KH_UNDECIDED_MAX, time.monotonic(), None
        while left:
            ask, left = left[:window], left[window:]
            window = min(most, window * 8)
            # A child the browse hides by navigation (``hidden``) is passed over: the check would admit it, and no browse lists it.
            ok = await self._kh_v3_admitted([u["id"] for u in ask if not u.get("hidden")], org_id=org_id, access=access, transaction=transaction)
            fresh += [u for u in ask if u["id"] in ok]
            admitted += [u["id"] for u in ask if u["id"] in ok]
            cut = ask[-1] if left or beyond else None
            if cut is None or decided(cut) or time.monotonic() - t0 > self._KH_UNDECIDED_BUDGET_S:
                break
            if not left:      # the children in hand are asked: the next ones, with the page listing what was admitted
                payload, left = await read(admitted, cut, most + 1)
                beyond, left, fresh = len(left) > most, left[:most], []
        if fresh:
            payload, _ = await read(admitted, None, 0)
        return payload, cut

    @staticmethod
    def _kh_v3_past(row: dict[str, Any], edge: dict[str, Any], *, descending: bool, direction: str) -> bool:
        """Whether ``row`` lies past ``edge`` in a page's order (away from its boundary)."""
        a, b = key_for(row, descending=descending), key_for(edge, descending=descending)
        return b < a if direction == "next" else a < b

    def _kh_v3_end_at(
        self, payload: dict[str, Any], cut: dict[str, Any] | None, *, limit: int, descending: bool, direction: str,
    ) -> dict[str, Any] | None:
        """Where a browse page ends when the undecided children past ``cut`` were not asked about (`_kh_v3_browse_undecided`): nowhere new when
        its ``limit + 1`` rows lie up to ``cut``; else its rows past ``cut`` are dropped and the edge returned, where the next page resumes. The edge
        may be a child the viewer may not open: the cursor that carries it seals it (`app.utils.kh_cursor`), so its key and id never reach the client."""
        rows = payload.get("rows") or []
        if cut is None or (len(rows) > limit and not self._kh_v3_past(rows[limit], cut, descending=descending, direction=direction)):
            return None
        payload["rows"] = [r for r in rows if not self._kh_v3_past(r, cut, descending=descending, direction=direction)]
        return {"nullRank": cut["nullRank"], "sortKey": cut["sortKey"], "id": cut["id"]}

    @staticmethod
    def _kh_v3_with_cut(result: dict[str, Any], cut: dict[str, Any] | None, resume: dict[str, Any] | None, *, include_total: bool) -> dict[str, Any]:
        """A browse page whose undecided children past ``cut`` were not asked about: its total and counts are a lower bound, and a page that ends
        at ``resume`` has more past it."""
        if cut is not None and include_total:
            result["totalCapped"] = True
        if resume is not None:
            result["hasMore"] = True
            result["resume"] = resume
        return result

    async def _kh_v3_admitted(
        self, ids: Iterable[str], *, org_id: str, access: dict[str, Any], transaction: str | None,
    ) -> frozenset[str]:
        """Of ``ids``, those the batch check admits. A browse lists them beside what its rules select, so it lists every child the viewer may open,
        by whatever arm of the check."""
        ids = set(ids)
        if not ids:
            return frozenset()
        return (await self.check_access("", org_id, node_ids=ids, access=access, transaction=transaction)).node_ids

    async def get_knowledge_hub_access_v3(
        self,
        user_key: str,
        org_id: str,
        *,
        transaction: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Who the user is for the batch check and the v3 listing, resolved once per
        request: ``grantee_ids`` (the user, the groups, roles and teams it holds a
        USER permission on, its organization), ``gated_app_ids`` (the one connector
        gate) and ``by_connector`` (records and groups granted directly,
        bucketed by connector). ``timeout``: seconds each statement may run, as
        ``check_access``'s; None keeps the backend's own limits."""
        raise NotImplementedError

    async def count_active_apps_by_type(self) -> dict[str, int]:
        """Active Apps per type (``unknown`` without one), for the connector_active
        gauge. A backend should count in the database; this default reads the
        type of every active App."""
        counts: dict[str, int] = {}
        for doc in await self.get_nodes_by_filters(
            CollectionNames.APPS.value, {"isActive": True}, return_fields=["type"],
        ) or []:
            app_type = doc.get("type") or "unknown"
            counts[app_type] = counts.get(app_type, 0) + 1
        return counts

    @abstractmethod
    async def count_records_by_indexing_status(self, *, timeout: float | None = None) -> dict[str, int]:
        """Records per ``indexingStatus``, ``unknown`` for those without one, for the records_by_indexing_status gauge.

        Every record node counts, deleted (trashed), internal and placeholder ones too: Neo4j and ArangoDB answer from
        their ``indexingStatus`` index without reading a record, which a filter on any other field would defeat.
        PostgreSQL has no such index and counts each org's records, every org's under a system context. ``timeout``:
        seconds the server may run the count (each org's statement on PostgreSQL); None keeps the store's own limits.
        Raises when a read fails or times out; never answers a partial count."""

    async def get_knowledge_hub_connector_grants(
        self,
        user_key: str,
        org_id: str,
        connector_id: str,
        *,
        transaction: str | None = None,
    ) -> list[str]:
        """One connector's bucket of ``get_knowledge_hub_access_v3``: the records
        and groups of ``connector_id`` granted directly, which is all that browsing
        inside it reads. A backend may answer from that connector's grantees alone;
        this default reads every grant."""
        access = await self.get_knowledge_hub_access_v3(user_key, org_id, transaction=transaction)
        return list(access["by_connector"].get(connector_id) or [])

    async def get_gated_apps(
        self, user_key: str, org_id: str, transaction: str | None = None,
    ) -> list[dict]:
        """The App documents of ``org_id`` this user passes the connector gate for."""
        raise NotImplementedError

    async def filter_accessible_record_ids(
        self,
        record_ids: list[str],
        user_id: str,
        org_id: str,
        *,
        transaction: str | None = None,
    ) -> set[str]:
        """The subset of ``record_ids`` the user may read, by the batch access
        check (``check_access``), for records reached by graph traversal rather
        than by search (a hit's parent, attachment or child). Not gated on
        ``indexingStatus``: a record that synced but did not index still has
        its permissions and its metadata. Placeholder and internal records are
        excluded — they are stubs, not content.

        Args:
            record_ids: Record ids to adjudicate.
            user_id: The ``userId`` field value, not the graph key.
            org_id: Tenant boundary.

        Returns:
            The readable ids. Empty means every id was denied.

        Raises:
            PermissionVerificationUnavailableError: the graph could not answer,
                including the caller's own lookup.
        """
        asked = {r for r in record_ids if r}
        if not asked:
            return set()
        try:
            user = await self.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id)
        except Exception as exc:
            raise PermissionVerificationUnavailableError() from exc
        user_key = (user or {}).get("id") or (user or {}).get("_key")
        if not user_key:
            return set()
        try:
            rows = await self._kh_v3_accessible_rows(
                user_key, org_id, list(asked), [], access=None, transaction=transaction,
            )
            rows, _ = await without_closed_chat_files(self, user_key, org_id, rows, transaction)
        except NotImplementedError:
            raise
        except Exception as exc:
            raise PermissionVerificationUnavailableError() from exc
        return {
            r["id"] for r in rows
            if r.get("id") in asked and not r.get("isInternal") and not r.get("isPlaceholder")
        }

    async def filter_accessible_virtual_record_ids(
        self,
        virtual_record_ids: list[str],
        user_id: str,
        org_id: str,
        *,
        trusted_app_ids: frozenset[str] | None = None,
        trusted_group_ids: frozenset[str] | None = None,
        scope_connector_ids: frozenset[str] | None = None,
        scopes: Iterable[RowScope] = (),
        transaction: str | None = None,
    ) -> dict[str, str]:
        """``{virtualRecordId: recordId}`` for the retrieved virtual record ids the
        user may read, by the batch access check (``check_access``). The record
        cited is live, indexed and, when ``scope_connector_ids`` is given, of one
        of those connectors (an empty set cites nothing); with ``scopes``, one
        that every scope admits.

        Nothing is trusted: ``trusted_app_ids`` and ``trusted_group_ids`` are
        accepted and ignored, and every id is checked.

        Args:
            virtual_record_ids: Virtual record ids returned by a search.
            user_id: The ``userId`` field value, not the graph key.
            org_id: Tenant boundary.

        Returns:
            The readable subset. Empty means every id was denied.

        Raises:
            PermissionVerificationUnavailableError: the graph could not answer,
                including the caller's own lookup.
        """
        asked = [v for v in dict.fromkeys(virtual_record_ids) if v]
        if not asked:
            return {}
        try:
            user = await self.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id)
        except Exception as exc:
            raise PermissionVerificationUnavailableError() from exc
        user_key = (user or {}).get("id") or (user or {}).get("_key")
        if not user_key:
            return {}
        check = await self.check_access(
            user_key, org_id, virtual_record_ids=asked, indexed_only=True,
            connector_ids=scope_connector_ids, scopes=scopes, transaction=transaction,
        )
        return dict(check.records_by_vrid)

    async def filter_nodes_with_permission_role(
        self,
        nodes: list[dict[str, str]],
        user_key: str,
        org_id: str,
        *,
        transaction: str | None = None,
        raise_on_error: bool = False,
    ) -> set[str]:
        """The ids among ``nodes`` (each ``{"id": str, "type": "record"|"recordGroup"}``)
        the user may access, by the batch access check (``check_access``).

        A failed check returns ``set()`` unless ``raise_on_error``, which
        re-raises it so the caller can tell a failure apart from "no access".
        """
        ids = [node.get("id") for node in nodes or [] if node.get("id")]
        if not ids or not user_key:
            return set()
        try:
            check = await self.check_access(user_key, org_id, node_ids=ids, transaction=transaction)
        except NotImplementedError:
            raise
        except Exception as exc:
            if raise_on_error:
                raise
            self.logger.warning("filter_nodes_with_permission_role: access check failed: %s", error_text(exc))
            return set()
        return set(check.node_ids)

    @abstractmethod
    async def get_record_parent_adjacency(
        self,
        record_ids: list[str],
        org_id: str,
        *,
        max_depth: int = 20,
        transaction: str | None = None,
    ) -> dict[str, Any]:
        """Batched upward parent-adjacency for retrieved records (one round trip).

        Structure + names only — does **not** apply breadcrumb priority or ACL.
        Every node is org-scoped (``orgId == org_id``; apps may omit orgId).

        Name coalesce (navigate-aligned)::

            app:          name → appName → _key
            record:       recordName → name → title → _key
            recordGroup:  groupName → name → _key

        Return shape::

            {
              "nodes": {
                "<id>": {"id": str, "type": "app"|"recordGroup"|"record", "name": str},
              },
              "parents": {
                "<child_id>": [
                  {"parent_id": str, "parent_type": str, "via": "nodeRelations"|"belongsTo"},
                  ...
                ],
              },
            }
        """
        pass

    @abstractmethod
    async def get_taxonomy_entities_for_record(
        self,
        record_key: str,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        """Taxonomy entities (category/subcategory/department/topic/language)
        directly linked to a single record via its ``belongsTo*`` edges.

        Not paginated and not org-scoped by traversal — the record itself
        pins the scope. Used by
        the MD5-dedup path (``SinkOrchestrator.sync_entities_for_duplicate``)
        to re-project a deduplicated record's already-copied taxonomy edges
        into the entities vector collection, so a shared category/topic/etc.
        picks up the duplicate's ``connectorId``/``recordGroupId``.

        Args:
            record_key: The record's ``_key`` (Arango) / ``id`` (Neo4j).
            transaction: Optional transaction ID.

        Returns:
            List of dicts shaped like ``EntityRecord`` source fields:
            ``{entityId, entityType, name, aliases, level, orgId}``, where
            ``aliases`` is a list of strings, ``level`` is the subcategory
            level (``"1"``/``"2"``/``"3"``) or None for every other entity
            type, and ``orgId`` is the node's org or None (a legacy node or a
            global department). ``sync_entities_for_duplicate`` reads all six.
        """
        pass

    @abstractmethod
    async def get_record_taxonomy_links(
        self,
        record_keys: list[str],
        transaction: str | None = None,
        *,
        include_departments: bool = False,
    ) -> list[dict[str, Any]]:
        """Every ``belongsTo*`` edge from the given records to a category,
        subcategory, topic or language node, with the spelling the record's
        own extraction gave that node.

        Rows are ``{recordId, collection, entityId, name, canonical,
        extractedName, migrated}``: ``name`` is the node's stored name,
        ``canonical`` whether the node is a per-org canonical node (it has a
        ``normalizedName``), ``extractedName`` the edge's own spelling or
        None, and ``migrated`` whether the edge was moved off a legacy node.
        ``app.services.graph_db.taxonomy.TaxonomyLink`` reads them.
        Departments are included only with ``include_departments`` (the
        record-delete cleanup); their rows carry the department's name and
        no spelling.

        Raises:
            Exception: on query failure; a partial answer would read as the
            records having fewer labels.
        """
        pass

    # ==================== Record filters (people) ====================

    async def record_filter_indexes_ready(self) -> bool:
        """Whether the indexes the record-filter pages read are built and serving on this store
        (``common.record_filter_indexes``). False makes the engine walk the reader's readable records itself, which is
        exact but slower; a store that has not implemented the reads below answers False."""
        return False

    async def record_filter_estimate(
        self, org_id: str, spec: "RecordFilterSpec", *, connector_ids: Sequence[str], ceiling: int,
    ) -> int:
        """How many records of ``org_id`` in ``connector_ids`` ``spec`` may match, counted up to ``ceiling`` (a bounded
        probe). It may count records no reader can open: it only picks which filter drives a search, never an outcome.

        Raises:
            GraphQueryError or the store's error: the read failed (never answered as 0).
        """
        raise NotImplementedError

    async def record_filter_page(
        self, org_id: str, spec: "RecordFilterSpec", *, connector_ids: Sequence[str], after: object, limit: int,
    ) -> tuple[list[tuple[str, str]], object]:
        """One page of the records of ``org_id`` in ``connector_ids`` that ``spec`` may match, as ``(record id, virtual
        record id)``: live, indexed (or holding an indexed copy) and with a virtual record id. ``after`` is the cursor the
        previous page returned (None for the first); the next cursor is None when nothing is left. A page holds at most
        ``limit`` rows per index range the store reads (Neo4j: its read window, ``RECORD_FILTER_NEO4J_WINDOW``, which is
        at least ``limit``), and may hold records the predicate then rejects or no
        reader can open; across all pages, no matching record is left out. The cursor is opaque to the caller.

        Raises:
            GraphQueryError or the store's error: the read failed (never answered as an empty page).
        """
        raise NotImplementedError

    async def record_filter_access(self, user_key: str, org_id: str, connector_id: str) -> dict[str, Any] | None:
        """``access`` for ``check_access`` on records of one connector, read once per search and connector; None lets
        each check read the grants it needs itself. It must hold no list that grows with the user's grants where the
        store can test a grant from the node instead (``check_access``'s ``probe``)."""
        return None

    async def record_filter_readable(
        self,
        user_id: str,
        org_id: str,
        *,
        connector_ids: Sequence[str],
        filters: Mapping[str, Any] | None,
        time_range: Mapping[str, Any] | None,
        exclude_app_ids: frozenset[str] = frozenset(),
        ceiling: int,
    ) -> tuple[list[str], bool]:
        """The virtual record ids of ``get_accessible_virtual_record_copies(user_id, org_id, filters, time_range,
        exclude_app_ids=...)`` restricted to ``connector_ids`` (the connectors and Collections the search reads), read by
        a walk that stops past ``ceiling``: ``(sorted vrids, True)`` when there are at most ``ceiling``, ``([], False)``
        otherwise. The same access semantics as that enumeration (gated apps, permission models, record-group and
        Collection inheritance, group, team and org grants, the source accounts a user authenticated as, the stores'
        handling of restricted pages, the metadata filters and dates); only the read is bounded: each sub-walk reads at
        most ``ceiling + 1`` rows, and a sub-walk that reaches that answers incomplete. The user is the one of
        ``user_id`` in ``org_id``; ``filters``' own scope keys are replaced by ``connector_ids``.

        The record-filter engine drives from it when every filter is too wide to drive from: it lists every record
        a readable copy could decide by, and the engine's access check still decides each one.

        Raises:
            GraphQueryError or the store's error: the read failed (never answered as nothing readable). On PostgreSQL,
            a call with no org bound raises.
        """
        raise NotImplementedError

    async def record_filter_matching(
        self, org_id: str, spec: "RecordFilterSpec", record_ids: Sequence[str],
    ) -> set[str]:
        """The ids among ``record_ids`` (records of ``org_id``) that ``spec``'s predicate admits, read from each record
        alone (its own fields and edges, never another record's). No access check. One read for the whole list: the
        caller bounds its size.

        Raises:
            GraphQueryError or the store's error: the read failed (never answered as no match).
        """
        raise NotImplementedError

    async def org_node_kinds(self, org_id: str, node_ids: Sequence[str]) -> dict[str, str]:
        """Of ``node_ids``, those that are a live record, record group or app of ``org_id``, each with its collection
        (``records``, ``recordGroups`` or ``apps``; a record wins over a group or app sharing its id). Another org's
        node, a trashed one and an unknown id are absent, and so is an id holding a NUL byte (no stored id can). An app is
        the org's by the shared app rule (``common.org_scope``: its ``orgId``, or, when the backfill left none, its one
        organisation link; on PostgreSQL ``access.app_of_org``). A record or group is the org's by its ``orgId``, or,
        when it has none, when its ``connectorId`` names an app of the org. An empty ``org_id`` names nothing. No access
        check. One read for the whole list: the caller bounds its size.

        Raises:
            GraphQueryError or the store's error: the read failed (never answered as "no such node"). On PostgreSQL,
            an ``org_id`` that is not the bound org raises.
        """
        raise NotImplementedError

    async def get_vrid_copies(
        self,
        org_id: str,
        vrids: Sequence[str],
        *,
        metadata_filters: Mapping[str, list[str]] | None,
        time_range: Mapping[str, Any] | None,
        after: tuple[str, str] | None,
        limit: int,
    ) -> list[tuple[str, str, str, str]]:
        """The records of ``org_id`` carrying one of ``vrids`` that pass the enumeration's own conditions on one record
        (live, indexed or holding an indexed copy, neither a placeholder nor internal, the metadata filters and the
        source-date bounds, read as ``get_accessible_virtual_record_ids`` reads them), as ``(record id, virtual record
        id, connector id, origin)``
        in ``(virtual record id, record id)`` order: at most ``limit`` rows past ``after`` (the last row of the
        previous call; None for the first). No access check: the caller checks each copy.

        Raises:
            GraphQueryError or the store's error: the read failed (never answered as no copies).
        """
        raise NotImplementedError

    @abstractmethod
    async def get_entity_candidate_records(
        self,
        refs: list[dict[str, Any]],
        org_id: str,
        *,
        record_types: list[str] | None = None,
        limit_per_entity: int = 20,
        offset: int = 0,
        transaction: str | None = None,
    ) -> "dict[tuple[str, str], EntityCandidateRows]":
        """Records linked to each knowledge-graph entity in ``refs``, scoped
        to the org and to each ref's connectors. **No permission check** —
        callers (``app.modules.retrieval.entity_permissions``) check every
        row before exposing it.

        Each ref is ``{"id": str, "type": str, "connectorIds": list[str]}``:
          - taxonomy types (``department``/``category``/``subcategory``/
            ``topic``/``language``): records with an outbound ``belongsTo*``
            edge to the entity node; ``subcategory`` matches levels 1-3.
          - ``record_group``: records with a ``belongsTo`` edge to the group
            (direct members only), and the group itself must be in ``org_id``.
          - ``record``: the record itself.
          - any other type: no rows.

        Every row satisfies ``orgId == org_id``, not deleted,
        ``connectorId IN ref["connectorIds"]`` and, when ``record_types`` is
        given, ``recordType IN record_types``. At most
        ``ENTITY_CANDIDATE_SCAN_CAP`` records are scanned per entity; within
        that scan rows are deduplicated, sorted by
        ``sourceLastModifiedTimestamp`` (falling back to
        ``updatedAtTimestamp``) descending then key ascending, and paged per
        entity with ``offset``/``limit_per_entity``. Runs at most one query
        per entity type present in ``refs``; the type→collection/label/edge
        mapping is fixed, never taken from caller input.

        Args:
            refs: Entities to list records for.
            org_id: Organization scope. Empty returns ``{}`` without querying.
            record_types: Optional record-type filter.
            limit_per_entity: Max rows per entity.
            offset: Rows to skip per entity.
            transaction: Optional transaction id.

        Returns:
            ``{(entity_type, entity_id): EntityCandidateRows}`` for every ref
            queried. ``EntityCandidateRows`` is a list of rows whose
            ``capped`` is true when the scan stopped at the cap, so the rows
            are not newest across all of the entity's records and paging past
            them does not mean there are no more.
            The key carries the type because ids are only unique within a
            collection, so an id-keyed result would let one type's rows
            overwrite another's. Each row is
            ``{"_key", "recordName", "recordType", "connectorId",
            "virtualRecordId", "webUrl", "sourceLastModifiedTimestamp",
            "updatedAtTimestamp"}``. A ref with no rows maps to ``[]``.

        Raises:
            Exception: on any query failure.
        """
        pass

    @abstractmethod
    async def get_record_ids_matching(
        self,
        record_ids: "Sequence[str]",
        org_id: str,
        *,
        people: "Sequence[dict[str, Any]] | None" = None,
    ) -> frozenset[str]:
        """The ids of ``record_ids`` whose record passes a request's people. **No permission check and
        no indexing gate**: the caller checks access itself.

        A returned record has ``orgId == org_id``, is live, is neither a placeholder nor internal, and passes every
        clause of ``people`` (one person ref per clause, as ``people_filter.resolve_people_refs`` builds them: the
        record and one of the clause's nodes of ``org_id`` share an ``entityRelations`` edge of the clause's types in
        its direction). An empty ``record_ids`` reads nothing.

        Raises:
            ValueError: more than ``RECORDS_MATCHING_MAX_IDS`` ids.
            Exception: on any query failure; never answered as no match.
        """
        pass

    @abstractmethod
    async def get_record_people(self, record_id: str, org_id: str) -> list[dict[str, Any]]:
        """Members and outside people (``person`` nodes) of ``org_id`` linked to the record, itself of
        ``org_id``, by an ``entityRelations``
        edge in either direction (record -> user from ``record_people``,
        user -> record from message mentions), each once:
        ``{"id", "name", "email"}``. ``name`` is the user's full name or
        None.

        Raises:
            Exception: on query failure.
        """
        pass

    @abstractmethod
    async def get_records_people_summary(
        self, record_ids: Sequence[str], org_id: str, *,
        author_edges: Sequence[str], modifier_edges: Sequence[str], name_from_email: bool = False,
    ) -> dict[str, dict[str, dict[str, Any] | None]]:
        """The Author and Last modified by of each record of ``org_id`` in ``record_ids``, in one query:
        ``{record_id: {"author": {"id", "collection", "name"} | None, "lastModifiedBy": {...} | None}}``.

        A role's person is a ``users`` or ``person`` node of ``org_id`` the record points at by an ``entityRelations``
        edge whose ``edgeType`` is in ``author_edges`` (``modifier_edges`` for Last modified by). The pick and the
        name are ``common.record_people_summary.pick_people_summary``'s: nameless nodes are left out (with
        ``name_from_email``, a ``users`` node with an email is kept and named by it), the earliest
        edge ``sourceTimestamp`` wins, then the node id. A record with no named person is absent. The caller decides
        which records the reader may see; this read checks no access.

        Raises:
            ValueError: an empty ``org_id``, an unknown edge type, or more than
                ``RECORDS_PEOPLE_SUMMARY_MAX_IDS`` ids, before any query.
            Exception: on query failure; never answered as "no people".
        """
        pass

    @abstractmethod
    async def get_record_organizations(self, record_id: str, org_id: str) -> list[dict[str, Any]]:
        """External organisations of ``org_id`` (``isExternal``, with
        ``parentOrgId == org_id``) linked to the record by an
        ``entityRelations`` edge, each once: ``{"id", "name"}``.

        Raises:
            Exception: on query failure.
        """
        pass

    @abstractmethod
    async def get_record_group_organization(
        self, record_group_id: str, org_id: str, transaction: str | None = None,
    ) -> str | None:
        """The external organisation of ``org_id`` a CRM account's record
        group belongs to (its ``dealOf`` edge), or None.

        Raises:
            Exception: on query failure.
        """
        pass

    @abstractmethod
    async def stamp_external_org_parents(self, org_id: str) -> int:
        """Set ``parentOrgId = org_id`` on the external organisations the
        org ``org_id`` has a ``prospect`` or ``customer`` edge to and
        that carry no owning org yet (written before accounts recorded one).
        Returns how many were stamped.

        Raises:
            Exception: on query failure.
        """
        pass

    @abstractmethod
    async def get_permitted_entity_records(
        self,
        refs: list[dict[str, Any]],
        org_id: str,
        user_key: str,
        *,
        app_level_connector_ids: list[str],
        record_types: list[str] | None = None,
        limit_per_entity: int = 20,
        offset: int = 0,
        window: int = 200,
        timeout_seconds: float | None = None,
        within: list[dict[str, list[str]]] | None = None,
        any_order: bool = False,
        by_key: bool = False,
        listed: bool = False,
        time_range: Mapping[str, Any] | None = None,
    ) -> "dict[tuple[str, str], PermittedEntityRows]":
        """One window of each entity's candidate records, filtered inside the
        query by connector or permission role. Not the access decision: the
        role test does not read the connector gate, and reads ``accessRule``
        only so far that a record needing its own grant (RESTRICTED,
        PARENT_AND_GRANT) takes its role from its own grants alone, never
        from what it inherits.

        Candidates are exactly those of :meth:`get_entity_candidate_records`
        (same refs, scoping, scan cap and newest-first order), narrowed by
        ``within`` before the scan cap when it is given. Of these, the
        window ``[offset, offset + window)`` is walked in order and a row is
        returned when:
          - its ``connectorId`` is in ``app_level_connector_ids``, or
          - the user ``user_key`` holds a permission role on it.
        Domain, "anyone" and link shares grant no access, as in every other
        access check.
        ``app.modules.retrieval.entity_permissions`` passes every candidate's
        connector, so the whole window comes back, and decides each row with
        :meth:`check_access`; the role test remains for callers that pass
        fewer.
        The walk stops after ``limit_per_entity`` permitted rows, so the
        permission work per entity is bounded by the window and usually ends
        sooner.

        Args:
            refs: Entities, shaped as for ``get_entity_candidate_records``.
            org_id: Organization scope. Empty returns ``{}`` without querying.
            user_key: The user's graph key. Empty returns ``{}``.
            app_level_connector_ids: Connectors whose records need no
                per-record check.
            record_types: Optional record-type filter.
            limit_per_entity: Max permitted rows per entity.
            offset: Candidates to skip per entity.
            window: Candidates to walk per entity.
            timeout_seconds: Optional server-side query limit.
            within: Scopes every candidate must lie in, each
                ``{"apps", "groups", "records"}``: a record lies in one when its
                ``connectorId`` is in ``apps``, its id is in ``records``, or it
                belongs directly to a record group in ``groups``. Narrowing
                before the cap keeps a small selection inside a large app from
                being crowded out by records outside it. None narrows nothing.
            any_order: The first ``window`` candidates in whatever order the
                store finds them, with no newest-first sort and no scan cap,
                so the read stops after ``window`` candidates however many the
                entity has. Only ``offset`` 0 is allowed. For an existence
                check: a row found is a candidate, and a ``window_size`` below
                ``window`` means every candidate was read. ``capped`` is False.
            by_key: Person refs only. Each ref's candidates in record id order
                (the store's string order), after the id the ref gives as
                ``after`` (none: from the start), the first ``window`` of
                them, with no scan cap: a ref's whole candidate set can be
                walked window by window, each resuming after the last id of the
                one before (the ``_key`` of the last row of the window). Only
                ``offset`` 0 is allowed, and not with ``any_order``. A
                ``window_size`` below ``window`` means every candidate was
                read. ``capped`` is False.
            listed: Person refs in an ``any_order`` or ``by_key`` window only (else
                ``ValueError``). The candidates are the records the Knowledge
                listing shows (live, never a placeholder or an internal
                record) whether or not their content is indexed, in place of
                the indexed records: the people filter's picker offers a
                person by the records the listing's Author filter finds.
            time_range: Date bounds every candidate must meet, in the keys and
                with the rules of a search's ``time_range``
                (``source_created_after_ms`` ... ``source_updated_before_ms``
                on ``sourceCreatedAtTimestamp`` / ``sourceLastModifiedTimestamp``;
                an upload passes a before-bound while upload times are undated,
                unless ``dated_only``). Applied with ``within``, before the scan
                cap, the order and the window, so ``capped``, ``window_size``
                and every offset are those of the dated candidates. None or
                empty bounds nothing, and the statement is the undated one.

        Returns:
            ``{(entity_type, entity_id): PermittedEntityRows}`` for every ref
            queried, rows in candidate order and shaped as the candidate rows.
            ``window_size`` and ``examined`` give the next offset
            (``offset + examined``); ``capped`` is as for the candidates.

        Raises:
            Exception: on any query failure, including the timeout.
        """
        pass

    @abstractmethod
    async def find_users(
        self, org_id: str, query: str, *, limit: int = 10, match_email: bool = True,
    ) -> list[dict[str, Any]]:
        """Users of ``org_id`` a person query names, active or not (stubs and
        guests included). ``query`` is matched case-insensitively, spaces
        collapsed: users whose email, full name or first + last name equals it;
        when none does, users whose full name, a word of it, or email local
        part starts with it (only for 3+ characters). Every user sharing the
        email of a match is returned too, so one person's several nodes come
        back together. With ``match_email`` False (the install hides emails,
        ``HIDE_EMAIL``) an email is no match key: neither a whole address nor
        a local part matches, and an email query returns nothing. No permission check, so a caller must not show a user
        until a record linking them is readable
        (``entity_permissions.readable_person_offsets``).

        Returns:
            ``{"id", "fullName", "email"}`` ordered by name: the first ``limit``
            matching people by name (a person is an email, or a node without
            one), each with all their nodes. An email query returns all its nodes.

        Raises:
            Exception: on any query failure.
        """
        pass

    @abstractmethod
    async def find_people(self, org_id: str, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
        """People of ``org_id`` who are not members (``people`` nodes) that a
        person query names. ``query`` is matched case-insensitively, spaces
        collapsed: full name or first + last name equals it; when none does,
        full name or a word of it starts with it (3+ characters). An email
        matches only when ``query`` is one whole address and equals the node's
        email: never a fragment, prefix or domain, and a query holding "@"
        that is not a whole address matches nobody. No permission check, so a
        caller must not show a person until a record linking them is readable
        (``entity_permissions.readable_person_offsets``).

        Returns:
            ``{"id", "fullName", "email"}`` ordered by name, at most ``limit``.

        Raises:
            Exception: on any query failure.
        """
        pass

    @abstractmethod
    async def find_named_nodes(
        self, org_id: str, fragment: str, *, limit: int, after: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """One page of the user and person nodes of ``org_id`` whose lower-cased full name, first + last name or email
        contains ``fragment`` (lower-cased by the caller): the same text match as ``find_people_linked_to_records``,
        without the records. For a lookup that applies its own name rules and access check (``people_lookup``): no
        exact-match preference, no permission check and no active-member filter.

        Returns:
            ``{"id", "collection", "fullName", "firstName", "lastName", "email"}`` ordered by collection, then id
            (byte order), after the ``(collection, id)`` keyset ``after`` when given; at most ``limit``. An empty
            ``fragment`` reads nothing.

        Raises:
            Exception: on any query failure; never answered as "no one".
        """
        pass

    @abstractmethod
    async def find_nodes_by_emails(
        self, org_id: str, emails: Sequence[str], *, limit: int | None = None, after: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """One page of the user and person nodes of ``org_id`` whose email, trimmed and lower-cased, is one of
        ``emails`` (given trimmed and lower-cased). No permission check and no active-member filter, as
        :meth:`find_named_nodes`. At most ``limit`` rows (``EMAIL_NODES_MAX``, ``graph_db.common.utils``, when None)
        are read: a caller that gets that many reads the next page with ``after`` and does not take one page as all.

        Returns:
            ``{"id", "collection", "fullName", "firstName", "lastName", "email"}`` ordered by collection, then id
            (byte order), after the ``(collection, id)`` keyset ``after`` when given. No ``emails`` reads nothing.

        Raises:
            Exception: on any query failure; never answered as "no one".
        """
        pass

    @abstractmethod
    async def find_people_linked_to_records(
        self,
        org_id: str,
        fragment: str,
        *,
        record_ids: Sequence[str],
        edge_types: Sequence[str],
    ) -> list[dict[str, Any]]:
        """The user and person nodes of ``org_id`` linked to at least one of
        ``record_ids`` by an ``entityRelations`` edge of one of ``edge_types``,
        each in the direction it is stored in (Record->node for
        ``PERSON_EDGES_TO_USER``, node->Record for ``PERSON_EDGES_FROM_USER``),
        whose lower-cased full name, first + last name or email contains
        ``fragment`` (lower-cased; empty: no name test). No limit and no scan
        cap: the set is bounded by ``record_ids``, which the caller has already
        checked the reader may read, so who comes back never depends on a
        record outside them. A node of another org is never returned, whatever
        the edges say. The name test is coarse on purpose: the caller applies
        the exact name rules (``people_filter.readable_people_named``).

        Returns:
            ``{"id", "collection" ("users" or "person"), "fullName",
            "firstName", "lastName", "email"}``, one per node, ordered by
            collection then id.

        Raises:
            Exception: on any query failure.
        """
        pass

    @abstractmethod
    async def get_person_nodes(self, org_id: str, ids: list[str], *, limit: int = 200) -> list[dict[str, Any]]:
        """The person nodes of ``org_id`` (members in ``users``, outsiders in
        ``person``) that are one of ``ids`` or share an email, compared
        case-insensitively, with one that is: every node of the people the
        ids name. An id is looked up in both collections, so a member and an
        outsider sharing an id both come back, told apart by ``collection``.
        An id of another org, or of no person node, names no one. No
        permission check: as ``find_users``.

        Returns:
            At most ``limit`` ``{"id", "collection", "name", "email"}``,
            ordered by id then collection; ``collection`` is ``users`` or
            ``person`` and ``name`` the node's full name.

        Raises:
            Exception: on any query failure.
        """
        pass

    @abstractmethod
    async def get_record_query_candidates(
        self,
        org_id: str,
        *,
        connector_ids: list[str],
        pushdown: "Pushdown",
        scan_cap: int = 20_000,
        timeout_seconds: float | None = None,
        within: list[dict[str, list[str]]] | None = None,
    ) -> "RecordCandidates":
        """The candidate records of a record query, as keys
        (``docs/record-query.md``). Not an access decision: the caller decides
        every one with ``check_access``, then reads the admitted ones with
        :meth:`get_record_query_rows`.

        Candidates are the records of ``org_id`` whose ``connectorId`` is in
        ``connector_ids`` that are queryable (live, not a placeholder, not an
        internal record, whatever their indexing: ``*_queryable_record``) and
        inside ``within`` exactly as
        ``get_permitted_entity_records`` applies it, and every condition in
        ``pushdown`` (``record_query.pushdown.Pushdown``), where a condition
        only classification satisfies also passes a record not classified
        yet (``record_query_rows.classification_pending``). The scan stops at
        ``scan_cap`` candidates and ``capped`` says more were left: a scope of
        exactly ``scan_cap`` is not capped, so a caller that rescans a capped
        scan with a bigger cap never reads a whole scope twice. One query per call
        (on PostgreSQL several, in one snapshot, and one whose ``timeout_seconds``
        are nearly up between two of them stops there and is ``capped`` too):
        the keys come back ordered as entity candidates are (newest first,
        then id), each with the timestamp it is ordered by.

        The query is built from fixed fragments and parameters only.

        With a ``walk`` key, the records walked from its roots (links one hop,
        then PARENT_CHILD into ``record_types``, one level past ``depth``, at
        most ``scan_cap`` records) are the only candidates, and the walk
        itself is returned as ``walk`` edges: every edge between walked
        records, deciding nothing about access.

        Returns:
            ``RecordCandidates(keys, capped, walk, walk_capped)``, ``keys``
            a list of ``CandidateKey(id, sort_ts)``.

        Raises:
            Exception: on any query failure, including the timeout.
        """
        pass

    @abstractmethod
    async def get_recent_record_keys(
        self,
        org_id: str,
        *,
        connector_ids: list[str],
        limit: int,
        after: tuple[int, str] | None = None,
        within: list[dict[str, list[str]]] | None = None,
        timeout_seconds: float | None = None,
    ) -> "list[CandidateKey]":
        """One page of the candidate records of ``org_id`` in ``connector_ids`` (the filter of the
        entity-candidate listing: live, searchable, inside ``within``; unlike :meth:`get_record_query_candidates`, it keeps
        the search gate), newest first. Not an access decision:
        the caller decides every one with ``check_access``.

        The order is the entity candidate order: ``sourceLastModifiedTimestamp``, else ``updatedAtTimestamp``, else 0
        (an upload's time counts as 0 where the deployment says so), descending, then record id ascending. The sort
        runs before the limit, so a page is the next ``limit`` records of the whole set and never a part of a scan cut
        short. ``after`` is the ``(sort_ts, id)`` of the last record of the page before: the page holds the records
        that sort after it, so every record lands on exactly one page, undated ones by their fallback time.

        Returns:
            At most ``limit`` ``CandidateKey(id, sort_ts)``; fewer means no record sorts after the last one.

        Raises:
            Exception: on any query failure, including the timeout.
        """
        pass

    @abstractmethod
    async def get_record_query_rows(
        self,
        org_id: str,
        *,
        admitted: "AdmittedIds",
        pushdown: "Pushdown",
        timeout_seconds: float | None = None,
    ) -> list[dict[str, Any]]:
        """The record query rows of the ``admitted`` ids in ``org_id``, in no
        particular order; an id that is not a live record of the org is left
        out. ``admitted`` is the access check's proof (``entity_permissions.admit``):
        the method takes no bare ids, so no record fact is read for a record the
        check has not admitted. A ValueError when ``admitted`` is for another org.

        Each row is a dict:
          ``_key``, ``externalRecordId`` (the source's id), ``recordName``,
          ``recordType``, ``connectorName``,
          ``connectorId``, ``recordGroupId``, ``externalParentId`` (the parent's id at
          the source), ``externalGroupId`` (the record group's id at the source), ``webUrl``, ``createdAt``
          (``sourceCreatedAtTimestamp``), ``updatedAt``
          (``sourceLastModifiedTimestamp``), ``version``, ``sourceAttributes``
          (the JSON text of the source's own fields, ``Record.source_attributes``);
          ``ticket``: ``{status, sourceStatus, priority, resolvedAt, dueAt,
          stateCategory, type, labels, milestone, fixVersions, components,
          iterations, iterationIds, storyPoints}`` from the Ticket node the record
          IS_OF_TYPE, or None; ``stateCategory`` is None on a ticket stored
          before categories were, and the evaluator reads its status instead;
          ``project``: ``{status, priority, leadName, health, progress,
          startAt, targetAt, completedAt, stateCategory}`` from the Project
          node (the dates its ``startDateTimestamp``,
          ``targetDateTimestamp``, ``completedAtTimestamp``), or None;
          ``pullRequest``: ``{status, stateCategory, labels, milestone,
          closedAt, mergedAt}`` from the pull request node (the dates its
          ``closedAtTimestamp``, ``mergedAtTimestamp``), or None; a missing
          ``stateCategory`` is read from the status as
          ``pull_request_state_category`` reads it;
          ``deal``: ``{amount, closeDate, isWon, isClosed}`` from the Deals
          node, or None;
          ``people``: ``[{role, id, collection, name, email}]``, one per person edge, ``role``
          the edge's ``edgeType`` and ``id`` the id ``search_entities``
          returns for that person, ``collection`` ``users`` (a member) or ``person``;
          ``organizations``: ``[{id, name}]`` over ``FOR_ACCOUNT`` and
          ``MENTIONS`` edges;
          ``links``: ``[{id, relation}]`` over record links in either
          direction, ``relation`` the link's ``relationshipType``;
          ``extractionStatus``, ``indexingStatus``, ``virtualRecordId``,
          ``contentRev``, ``mimeType`` as stored;
          ``commenterCount`` as stored (None when the record has none), and
          ``commenterEdges``, the number of the record's ``COMMENTED_BY``
          edges to a person of the org, counted in the store (``people`` is
          capped, so it is never counted from there);
          ``authorsPartial`` as stored (None when the record has none: read
          as true, a chat record's authors may be a lower bound);
          ``assigneeStated``, whether the Ticket or pull request node names an
          assignee (a name, an email or a source id), linked by an edge or not;
          None for a record with neither node: nothing says it names nobody;
          ``entities``: ``[{type, id}]``, the entities of ``pushdown`` of a
          ``CLASSIFIED_ENTITY_TYPES`` type the record links to, since the
          scan also passes records not classified yet.
        A value the graph does not hold is None, never a default.

        Raises:
            Exception: on any query failure, including the timeout.
        """
        pass

    async def count_record_query_rows(
        self,
        org_id: str,
        *,
        admitted: "AdmittedIds",
        pushdown: "Pushdown",
        fields: "RowFields",
        timeout_seconds: float | None = None,
    ) -> list[tuple[dict[str, Any], int]]:
        """What the rows of ``get_record_query_rows`` say of ``fields``, each different combination once, with how many
        of the ``admitted`` ids hold it. A combination holds every name of ``fields`` and nothing else: ``None`` for a
        value the record does not hold, and for a node it does not have. The people it holds are at least those
        ``pushdown``'s facts decide on, whole and in one order. Two values that are equal to the store may be one combination only
        where they are the same number (1 and 1.0); a combination may come more than once."""
        from app.modules.retrieval.record_query.folded import fold_rows

        rows = await self.get_record_query_rows(org_id, admitted=admitted, pushdown=pushdown, timeout_seconds=timeout_seconds)
        return fold_rows(rows, fields)

    @abstractmethod
    async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict[str, frozenset[str] | None]:
        """Which record types of each connector in ``app_ids`` carry which
        person role, as ``"RECORD_TYPE:EDGE_TYPE"`` strings.

        The set is exact once ``backfill_role_carriers`` has paged through
        the connector under the current person-role edge types and writer
        protocol (``common.utils.role_carriers_version``, kept on the
        connector as ``roleCarriersVersion``): the writers add a pair the first
        time an edge of that type reaches a record of that type, and nothing
        removes one. Before that, and whenever the stored version is not the
        current one (a connector completed under other edge types), the value
        is None (not known); a connector with no node is left out.
        """
        pass

    @abstractmethod
    async def get_commenter_backfill_stamps(self, org_id: str, app_ids: list[str]) -> dict[str, int | None]:
        """The commenter backfill version each connector in ``app_ids`` stored on its node once the backfill passed
        every record (``data_processor/commenters.py``, ``commentersBackfilled``), or None for one that has stored none.
        A connector with no node in ``org_id`` is left out. Connector-level metadata only, filtered by ``orgId`` in the
        store.

        Raises:
            Exception: on any query failure. The caller reads a failure as not stamped, which only adds a note.
        """
        pass

    @abstractmethod
    async def get_connector_declarations(self, org_id: str, app_ids: list[str]) -> dict[str, str | None]:
        """The declaration each connector in ``app_ids`` stored on its node, as the JSON text it wrote
        (``app.connectors.core.interfaces.connector.declaration``), or None for a connector that has stored none. A
        connector with no node in ``org_id`` is left out. One read for all of them; the text is not parsed here.

        Connector-level metadata only (no record, record id, value or count), readable by every user of the connector;
        the reader passes only the connector ids already in the asker's scope, never one a client supplied. Filtered
        by ``orgId`` in the store: another org's connector is left out.

        Raises:
            GraphQueryError: on any query failure. An outage is never "undeclared": undeclared changes which default
                answers, so reading a failure as undeclared would give a different exact number.
        """
        pass

    @abstractmethod
    async def set_connector_declaration(self, org_id: str, app_id: str, declaration: str) -> bool | None:
        """Store ``declaration`` (the canonical JSON text) on the connector's node, in one conditional write.

        Returns True when it was written, False when the node already held exactly this text (nothing is written),
        and None when ``org_id`` has no connector ``app_id``.

        Raises:
            Exception: on any query failure.
        """
        pass

    @abstractmethod
    async def backfill_role_carriers(self, org_id: str, app_id: str, *, limit: int = 500) -> bool | None:
        """One page of the backfill: add the pairs the person edges of the
        connector's next ``limit`` records carry (by id, after the cursor its
        node keeps, which belongs to the version it was read for), then move
        the cursor, or, once a page comes back short, clear it and mark the
        set exact for the current version. Returns True when the set is
        exact (True too for a connector with no node), False when more pages
        remain, and None when another process holds the connector's backfill
        (a claim with an owner and a time limit on the connector node, taken
        at the first page and renewed with each): ask again later.

        One page is one bounded read, so a connector of any size is
        backfilled in steps that each fit a store timeout, and a backfill
        stopped anywhere resumes where it stopped (the claim of a stopped
        process runs out). Safe beside concurrent writes and beside another
        process backfilling the same connector: the writers and the backfill
        only add pairs, each as a write of its own that never replaces
        another's, and the cursor is written only by the claim's owner and
        only forward."""
        pass

    @abstractmethod
    async def backfill_chat_authors(self, org_id: str, app_id: str, *, limit: int = 500) -> bool | None:
        """One page of the chat-author backfill (``chat_authors``): the connector's next ``limit`` records by id after
        the cursor its node keeps. Each ``MESSAGE`` record among them that has no ``AUTHORED_BY`` edge to a user or
        person gets one to each user with an ``INVOLVED_IN`` edge to it, as the connector's writer would write it
        (origin INFERRED, ``source`` the connector, ``sourceTimestamp`` the record's source created time); a record that
        has an author edge is left as it is. The pair ``MESSAGE:AUTHORED_BY`` is noted on the connector before the
        edges. One unit of work per page: a record is copied whole or not at all, and the cursor moves in the same
        unit; the page that comes back short writes ``chatAuthorsVersion`` there too. No call to the source.

        Returns True when the connector is stamped (True too for a connector with no node), False when more pages
        remain, and None when another process holds the backfill (a claim with an owner and a time limit on the
        connector node): ask again later. A failed page raises and leaves the cursor where it was.
        """
        pass

    @abstractmethod
    async def chat_records_unmarked(self, org_id: str, app_id: str) -> bool:
        """Whether a ``MESSAGE`` record of the connector has no ``authorsPartial`` (stored before a write marked it):
        stops at the first one. The chat-author backfill stamps ``CHAT_AUTHORS_VERSION`` only when none is left. Raises on
        a failed read."""
        pass

    @abstractmethod
    async def get_chat_author_stamps(self, org_id: str, app_ids: list[str]) -> dict[str, int | None]:
        """``{app id: chatAuthorsVersion}`` of the connectors of ``org_id`` among ``app_ids`` (None where it is not
        written); a connector with no node is left out. Raises on a failed read."""
        pass

    @abstractmethod
    async def get_taxonomy_entity_membership(
        self,
        refs: list[dict[str, Any]],
        org_id: str,
        transaction: str | None = None,
    ) -> dict[tuple[str, str], dict[str, list[str]]]:
        """Which connectors and record groups still reach each taxonomy entity,
        person, organisation or named entity, from the graph: the distinct
        ``connectorId`` / ``recordGroupId`` of non-deleted records in ``org_id``
        with a ``belongsTo*`` edge to it, for a named entity a
        ``mentionsEntity`` edge to it, for an organisation an
        ``entityRelations`` edge from the record to it, or for a person an
        ``entityRelations`` edge in either direction (a person or organisation
        of another org reaches nothing).

        The entity vector store's stored membership is only a projection of
        this; connector cleanup uses it before deleting a point that looks
        exclusive to the deleted connector.

        Args:
            refs: ``{"id": str, "type": str}`` for ``department``, ``category``,
                ``subcategory`` (levels 1-3), ``topic``, ``language``,
                ``person``, ``organization`` or ``named_entity``; other types
                are ignored.
            org_id: Organization scope. Empty returns ``{}`` without querying.
            transaction: Optional transaction id.

        Returns:
            ``{(entity_type, entity_id): {"connectorIds": [...],
            "recordGroupIds": [...]}}`` for every supported ref; an entity no
            record reaches maps to empty lists.

        Raises:
            Exception: on any query failure.
        """
        pass

    @abstractmethod
    async def get_unreached_taxonomy_entities(
        self,
        refs: list[dict[str, Any]],
        org_id: str,
        transaction: str | None = None,
    ) -> set[tuple[str, str]]:
        """The taxonomy entities in ``refs`` that no non-deleted record of
        ``org_id`` reaches over a ``belongsTo*`` edge any more, or whose node
        is gone. The record-delete cleanup deletes their entity points.

        Reaching is counted over every connector, knowledge base and copy of a
        record, as in ``get_taxonomy_entity_membership``, but each entity stops
        at its first live record, so an entity most of the org links to (a
        language) costs one edge read, not one per record.

        Args:
            refs: ``{"id": str, "type": str}`` for ``department``, ``category``,
                ``subcategory`` (levels 1-3), ``topic`` or ``language``; other
                types are never returned.
            org_id: Organization scope. Empty returns an empty set without
                querying.
            transaction: Optional transaction id.

        Returns:
            ``{(entity_type, entity_id)}`` of the unreached refs.

        Raises:
            Exception: on any query failure, never an empty answer.
        """
        pass

    @abstractmethod
    async def find_taxonomy_nodes(
        self,
        collection: str,
        org_id: str,
        normalized_names: list[str],
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        """Canonical taxonomy nodes of ``org_id`` whose ``normalizedName`` or one
        of whose ``normalizedAliases`` is in ``normalized_names`` (Tier 0 of
        ``app.modules.entity_resolution``).

        Only nodes written with ``orgId`` and ``normalizedName`` match; legacy
        global nodes (created by name alone) are never returned, by design,
        and neither is a node merged into another (``mergedInto`` set).
        ``collection`` must be one of ``TAXONOMY_COLLECTIONS``
        (``app.services.graph_db.taxonomy``); anything else returns ``[]``.

        Returns:
            ``[{"id", "name", "normalizedName", "aliases",
            "normalizedAliases"}]``; the two alias fields are always lists and
            aligned by position.

        Raises:
            Exception: on query failure. The resolver decides whether that
                fails the record (apply mode) or is logged (shadow mode).
        """
        pass

    @abstractmethod
    async def move_taxonomy_edges(
        self,
        collection: str,
        from_key: str,
        to_key: str,
        org_id: str,
        *,
        set_merged_from: str | None,
        only_merged_from: str | None = None,
        provenance: str = "mergedFrom",
        dry_run: bool = False,
        transaction: str | None = None,
    ) -> int:
        """Move the record edges of ``org_id``'s records from taxonomy node
        ``from_key`` to ``to_key`` in ``collection``, keeping each edge's
        properties. A forward move keeps an edge's existing ``mergedFrom`` and
        otherwise sets ``set_merged_from``, so chained merges keep each edge's
        origin. With ``only_merged_from`` (undoing a merge), only edges whose
        ``mergedFrom`` equals it move, and ``mergedFrom`` is set to
        ``set_merged_from`` (normally None). An edge whose record already
        links to ``to_key`` is removed instead of duplicated. Batched and
        idempotent.

        ``provenance`` names the edge field the move records and filters on:
        ``mergedFrom`` for merges, ``migratedFrom`` for legacy migrations, so
        undoing one never hides the other's edges. Restoring with
        ``migratedFrom`` also clears ``mergedFrom``: an edge back on its legacy
        node has no merge history left.

        ``to_key`` must be a node of ``org_id``; only a ``migratedFrom``
        restore may land on a legacy node (no ``orgId``). Trashed records'
        edges move too, so a restored record finds its taxonomy. Matching
        edges are found once and moved by id in batches.

        Returns:
            How many edges matched (with ``dry_run``, how many would move).

        Raises:
            ValueError: for a non-taxonomy collection, a missing key or org,
                ``from_key == to_key``, an unknown provenance field, or (when
                not a dry run) a ``to_key`` node that does not exist or is
                not one ``org_id``'s edges may land on.
            Exception: on query failure.
        """
        pass

    @abstractmethod
    async def find_legacy_taxonomy_nodes(
        self,
        collection: str,
        org_id: str,
        limit: int,
        after_key: str | None = None,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        """Legacy nodes of ``collection`` (no ``orgId``) that records of
        ``org_id`` link to, with how many distinct such records each has,
        ordered by key after ``after_key``. Walks the org's records, trashed
        ones included, and their edges; meant for an offline migration, not
        a request path.

        Returns:
            ``[{"_key", "name", "records"}]``, at most ``limit``.
        """
        pass

    @abstractmethod
    async def find_merged_taxonomy_nodes_with_edges(
        self,
        collection: str,
        org_id: str,
        limit: int,
        after_key: str | None = None,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        """Nodes of ``org_id`` in ``collection`` that were merged into another
        (``mergedInto`` set) yet still have record edges from the org's
        records, trashed ones included, with how many distinct such records
        each has, ordered by key after ``after_key``. Indexing that resolved
        to a node just before it was merged links to it afterwards; these are
        the edges a re-run of the merge would move.

        Returns:
            ``[{"_key", "name", "mergedInto", "records"}]``, at most ``limit``.
        """
        pass

    @abstractmethod
    async def find_organizations(
        self,
        org_id: str,
        keys: list[str],
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        """External organisations of org ``org_id`` (CRM accounts and
        extracted ones) whose ``normalizedName`` is one of ``keys``.

        Returns:
            ``[{"id", "name", "normalizedName"}]``.
        """
        pass

    @abstractmethod
    async def create_organization_if_absent(
        self,
        org_id: str,
        node: dict[str, Any],
        transaction: str | None = None,
    ) -> None:
        """Create an extracted organisation of org ``org_id`` unless a node
        with ``node["id"]`` exists; an existing node is left as it is.

        ``node`` carries ``id``, ``name`` and ``normalizedName``; the node is
        external and active, so every organisation query treats it like a
        CRM account.
        """
        pass

    @abstractmethod
    async def delete_record_entity_relations(
        self,
        record_id: str,
        to_collection: str,
        origin: str,
        transaction: str | None = None,
    ) -> int:
        """Delete the ``entityRelations`` edges from record ``record_id`` to
        nodes of ``to_collection`` whose ``origin`` is ``origin``. An edge
        without one predates origins and counts as INFERRED, so a connector
        sync and a re-extraction each replace only their own edges.

        Returns:
            How many edges were deleted.
        """
        pass

    @abstractmethod
    async def replace_record_entity_relations(
        self,
        record_id: str,
        to_collections: list[str],
        origin: str,
        edges: list[dict],
        transaction: str | None = None,
        *,
        keep_edge_types: Collection[str] = (),
    ) -> frozenset[str]:
        """Replace the record's ``entityRelations`` edges of ``origin`` to nodes of
        ``to_collections`` with *edges*. A failed write must leave the old edges,
        even with no transaction, or a caller that logs the failure and commits.
        Old edges whose ``edgeType`` is in *keep_edge_types* are not deleted;
        new edges of those types are still written.

        Returns the ``_to`` of each edge to a ``person`` node that was removed
        after the caller looked it up and that the record is saved without
        (empty when every one was linked): a caller that counts or marks what it
        linked counts only the rest.
        """

    #: True where a failed write fails its whole transaction, so a caller never retries one record's write alone and may
    #: hold the writes of a slice back to send them together (``replace_records_entity_relations``, ``batch_create_edges``).
    defers_writes: bool = False

    async def replace_records_entity_relations(
        self,
        edges_by_record: Mapping[str, list[dict]],
        to_collections: list[str],
        origin: str,
        transaction: str | None = None,
        *,
        keep_edge_types: Collection[str] = (),
    ) -> dict[str, frozenset[str]]:
        """``replace_record_entity_relations`` for each record of *edges_by_record*, with the same collections, origin
        and kept types; by record, the people each is saved without (records with none left out). One call per
        record here; a store may write them together."""
        gone: dict[str, frozenset[str]] = {}
        for record_id, edges in edges_by_record.items():
            if missing := await self.replace_record_entity_relations(
                record_id, to_collections, origin, edges, transaction, keep_edge_types=keep_edge_types,
            ):
                gone[record_id] = frozenset(missing)
        return gone

    @abstractmethod
    async def get_organization_record_reach(
        self,
        org_id: str,
        keys: list[str],
        transaction: str | None = None,
        *,
        record_cap: int | None = None,
    ) -> dict[str, dict[str, Any]]:
        """For each of ``keys`` that is an external organisation of org
        ``org_id``: how many live records of the org name it (EXTRACTED
        edges), and whether a connector knows it (a record group's ``dealOf``
        edge, an org's ``prospect``/``customer`` edge, or an INFERRED
        record edge). Trashed records count for neither. With
        ``record_cap``, counting stops there: deciding the searchability
        threshold need not walk every record of a much-named organisation.

        Returns:
            ``{key: {"records": int, "inferred": bool}}``; other keys are left out.
        """
        pass

    @abstractmethod
    async def create_taxonomy_node_if_absent(
        self,
        collection: str,
        node: dict[str, Any],
        transaction: str | None = None,
    ) -> None:
        """Insert a canonical taxonomy node, keeping the existing one if the
        key is already taken.

        ``node`` carries ``id`` (the deterministic key from
        ``taxonomy_node_key``), ``name``, ``normalizedName``, ``orgId`` and
        ``createdAtTimestamp``. The insert is idempotent and never updates an
        existing document, so the first spelling to create a node stays its
        display name and two concurrent creators converge on one node.
        ``aliases`` are not written here; see ``add_taxonomy_aliases``.

        Raises:
            ValueError: when ``collection`` is not a taxonomy collection.
            Exception: on write failure.
        """
        pass

    @abstractmethod
    async def ensure_taxonomy_hierarchy_edge(
        self,
        child_collection: str,
        child_key: str,
        parent_key: str,
    ) -> None:
        """Link a subcategory node to its parent (``interCategoryRelations``)
        unless the edge exists, outside any transaction.

        ``child_collection`` is a subcategory level; the parent collection
        follows from it (``CATEGORY_HIERARCHY_PARENTS``). Records sharing a
        new chain call this at once: the write is idempotent, safe under
        concurrent callers, and never leaves two edges for one pair.

        Raises:
            ValueError: when ``child_collection`` is not a subcategory level.
            Exception: on write failure.
        """
        pass

    @abstractmethod
    async def add_taxonomy_aliases(
        self,
        collection: str,
        key: str,
        aliases: list[str],
        normalized_aliases: list[str],
        *,
        org_id: str,
        max_aliases: int = MAX_TAXONOMY_ALIASES,
        transaction: str | None = None,
    ) -> None:
        """Union ``aliases`` into the node's ``aliases`` list and
        ``normalized_aliases`` into ``normalizedAliases``, both capped at
        ``max_aliases`` entries, in one atomic statement. The two lists are
        positional pairs (display spelling, its normalized form). The union is
        taken on pairs, keyed by normalized form, so the stored lists stay
        aligned at the same length through dedupe and the cap.

        Only a node of ``org_id`` is written. A legacy node (no ``orgId``)
        is shared by every org, and another org's node is not this org's to
        name; for either the call is a no-op, so one tenant's spellings never
        reach another's entity search.

        A no-op when ``aliases`` is empty or the node does not exist.

        Raises:
            ValueError: when ``collection`` is not a taxonomy collection, or
                ``org_id`` is empty.
            Exception: on write failure.
        """
        pass

    @abstractmethod
    async def create_named_entities_if_absent(self, nodes: list[dict]) -> None:
        raise NotImplementedError

    @abstractmethod
    async def find_named_entities(self, org_id: str, kind: str, norm_keys: list[str]) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    async def get_named_entities_by_ids(self, org_id: str, ids: list[str]) -> list[dict]:
        """``{id, kind, name, normKey, normalizedAliases}`` of the org's named-entity nodes among ``ids``."""
        raise NotImplementedError

    @abstractmethod
    async def find_named_entities_by_alias(
        self, org_id: str, pairs: list[tuple[str, str]], limit: int = 3
    ) -> list[dict]:
        """Nodes carrying a ``(kind, key)`` pair's key as an alias other than their own
        key, at most ``limit`` per pair, each row tagged with that ``key``."""
        raise NotImplementedError

    @abstractmethod
    async def find_named_entities_by_key_prefix(
        self, org_id: str, prefixes: list[tuple[str, str]], limit: int = 21
    ) -> list[dict]:
        """Nodes whose key is a ``(kind, key)`` pair's key followed by more words,
        at most ``limit`` per pair, each row tagged with that ``key``."""
        raise NotImplementedError

    @abstractmethod
    async def get_named_entity_mentions_in_records(
        self, org_id: str, entity_ids: list[str], record_ids: list[str]
    ) -> list[dict]:
        """Mention edges between ``record_ids`` (records the caller already resolved)
        and ``entity_ids``: ``{recordId, entityId, blockIndexes, extractedNames, mentionCount}``."""
        raise NotImplementedError

    @abstractmethod
    async def get_named_entity_mentions_from_records(self, org_id: str, record_ids: list[str]) -> list[dict]:
        """Every named-entity mention edge from ``record_ids`` (records the caller can
        read): ``{recordId, entityId, kind, extractedNames}``; merged nodes left out."""
        raise NotImplementedError

    @abstractmethod
    async def get_named_entity_date_spans(
        self, org_id: str, record_ids: list[str], start_ms: int, end_ms: int,
    ) -> dict[str, tuple[bool, int]]:
        """Each record among ``record_ids`` with a date value overlapping [start_ms, end_ms):
        whether it names a date in it (one starting in it, no longer than it or than a day),
        and the narrowest span in milliseconds of its dates overlapping it."""
        raise NotImplementedError

    @abstractmethod
    async def get_named_entity_values_in_records(
        self, org_id: str, query: "NamedEntityQuery | None", record_ids: list[str], per_record: int = 10,
    ) -> dict[str, list[str]]:
        """For ``record_ids`` (records the caller already resolved), the names of
        their values that satisfy ``query``'s value constraints, up to
        ``per_record`` each, largest first. Entity-node constraints are ignored."""
        raise NotImplementedError

    @abstractmethod
    async def add_named_entity_aliases(
        self, org_id: str, kind: str, key: str, aliases: list[str], normalized: list[str]
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    async def query_named_entities(self, org_id: str, query) -> dict:  # noqa: ANN001
        raise NotImplementedError

    @abstractmethod
    async def get_records_for_named_entities(
        self,
        org_id: str,
        entity_ids: list[str] | None = None,
        query=None,  # noqa: ANN001
        limit: int = 5000,
        within: list[str] | None = None,
        time_range: Mapping[str, Any] | None = None,
    ) -> dict:
        """Records matching every constraint. With ``within``, only those record ids
        are considered, so a caller's answer never depends on records it cannot read.
        With ``time_range`` (a search's date bounds, as for
        ``get_permitted_entity_records``) only the matched records inside it are
        returned; whether the filter is too broad (``truncated``) is still decided
        on the filter alone."""
        raise NotImplementedError

    @abstractmethod
    async def get_named_entities_for_record(self, record_id: str) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    async def copy_named_entity_mentions(self, source_key: str, target_key: str, *, fence: CopyFence | None = None) -> int:
        """Give the target the source's mentions. With ``fence`` (see ``CopyFence``) nothing is written while either record is on another
        revision, and a copy it refused raises ``CopyFenceError``."""
        raise NotImplementedError

    def is_named_entity_write_retryable(self, error: BaseException) -> bool:
        return False

    @abstractmethod
    async def find_orphan_named_entities(
        self,
        org_id: str,
        batch_size: int = 200,
        marked_before_ms: int | None = None,
        skip_kinds: list[str] | None = None,
    ) -> list[str]:
        """Keys :meth:`delete_orphan_named_entities` would delete now, without deleting
        them, leaving out ``skip_kinds``."""
        raise NotImplementedError

    @abstractmethod
    async def delete_orphan_named_entities(
        self,
        org_id: str,
        batch_size: int = 200,
        marked_before_ms: int | None = None,
        entity_ids: list[str] | None = None,
    ) -> list[str]:
        """Delete entities no record mentions. With ``marked_before_ms``, only those
        marked orphaned at or before it, so a node written a moment ago and not yet
        linked is not removed. With ``entity_ids``, only those of them still orphaned."""
        raise NotImplementedError

    @abstractmethod
    async def mark_orphan_named_entities(self, org_id: str, now_ms: int, batch_size: int = 200) -> int:
        raise NotImplementedError

    @abstractmethod
    async def clear_orphan_named_entity_marks(self, org_id: str, batch_size: int = 200) -> int:
        raise NotImplementedError

    @abstractmethod
    async def delete_dangling_named_entity_mentions(self, entity_ids: list[str]) -> int:
        raise NotImplementedError

    @abstractmethod
    async def schedule_named_entity_persist_retry(
        self, org_id: str, record_id: str, error: str, attempts_so_far: int = 0,
    ) -> int:
        """Record that ``record_id``'s named-entity write failed: due again after a
        backoff that doubles per failure. ``attempts_so_far`` carries a retry's count
        when its marker is already gone (its claim committed before the failure).
        Returns the record's failure count."""
        raise NotImplementedError

    @abstractmethod
    async def schedule_named_entity_reproject(self, org_id: str, record_id: str) -> None:
        """Queue the record's stored extraction to be written again, due now, counting no
        failure; a record with a pending retry or re-extraction keeps that one."""
        raise NotImplementedError

    @abstractmethod
    async def get_due_named_entity_persist_retries(self, limit: int, *, reextract: bool = False) -> list[dict]:
        """Retries due now, oldest first: ``recordId``, ``orgId``, ``attempts``, ``dueAt``.
        ``reextract`` selects the re-extraction jobs instead of the write retries."""
        raise NotImplementedError

    @abstractmethod
    async def schedule_named_entity_reextract(self, org_id: str, record_id: str) -> None:
        """Queue ``record_id`` to have its named entities extracted again from its
        stored blocks, due now. A normal write of the record drops it."""
        raise NotImplementedError

    @abstractmethod
    async def clear_named_entity_persist_retry(
        self, record_id: str, due_at: int | None, transaction: str | None = None,
    ) -> bool:
        """Drop the retry, only while its due time is still ``due_at``; with no
        ``due_at``, whatever is pending. Returns whether one was dropped."""
        raise NotImplementedError

    @abstractmethod
    async def resolve_named_entity_redirects(self, org_id: str, ids: list[str]) -> dict[str, str]:
        """Each named-entity id mapped to the node it was finally merged into."""
        raise NotImplementedError

    @abstractmethod
    async def replace_named_entity_values(
        self, record_id: str, docs: list[dict], transaction: str | None = None,
    ) -> None:
        """Make ``docs`` the typed values (dates, amounts, quantities…) the record mentions."""
        raise NotImplementedError

    @abstractmethod
    async def delete_dangling_named_entity_values(self, org_id: str, batch_size: int = 200) -> int:
        """Remove value rows whose record no longer exists; returns how many."""
        raise NotImplementedError

    # Data explorer: bounded, read-only reads of one org's raw graph, for the operator's explorer
    # (app/modules/data_explorer). Every one of them raises the store's error when the read fails: an
    # explorer that showed an outage as an empty graph would mislead the person debugging it.
    # On Neo4j and ArangoDB a node is in the org when its ``orgId`` is the org's; a neighbour without an
    # ``orgId`` is shown only through an anchor that is in the org. PostgreSQL scopes by row-level security.

    @abstractmethod
    async def explorer_collection_counts(self, org_id: str, *, cap: int) -> dict[str, dict[str, int]]:
        """``{"nodes": {collection: count}, "edges": {collection: count}}`` for the org's non-empty
        collections. Each count stops at ``cap``: a count equal to ``cap`` means "at least ``cap``"."""
        raise NotImplementedError

    @abstractmethod
    async def explorer_find_nodes(
        self, org_id: str, collection: str, *, field: str | None = None, op: str = "eq",
        value: str | None = None, limit: int = 50, after: str | None = None,
    ) -> list[dict]:
        """Up to ``limit`` nodes of ``collection``, each with its ``id``, in id order after ``after``.
        With ``field``, only nodes whose top-level ``field`` (``id`` included) compares to ``value`` as a
        string: ``op`` is ``eq``, ``prefix`` or ``contains`` (case-insensitive). The caller validates
        ``field``; it is passed as data, never pasted into a query."""
        raise NotImplementedError

    @abstractmethod
    async def explorer_edge_counts(
        self, org_id: str, collection: str, node_id: str, *, cap: int,
    ) -> list[dict[str, Any]]:
        """``[{"edgeCollection", "direction": "out"|"in", "count"}]`` for the edges of one node, one entry
        per non-empty pair. Each count stops at ``cap``."""
        raise NotImplementedError

    @abstractmethod
    async def explorer_neighbours(
        self, org_id: str, collection: str, node_id: str, *, edge_collection: str, direction: str,
        limit: int = 100, after: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Up to ``limit`` edges of ``edge_collection`` leaving (``out``) or reaching (``in``) the node,
        each ``{"edge": {"collection", "from", "to", "key", "props"}, "node": {"collection", "id",
        "doc"}, "cursor"}`` with ``from``/``to`` as ``collection/id`` and ``doc`` the far node (``None`` when
        that node is missing). An edge whose far node is in another org is left out. Items come in a stable
        order; ``after`` is the ``cursor`` of the last item of the previous page (opaque, store-specific)."""
        raise NotImplementedError
