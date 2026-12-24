"""Resolve and rewrite VRID-level connector/group membership on vector points.

Graph records are the source of truth. Vector points are keyed by virtual
record ID (content identity), so one VRID can attach to several connector
instances and record groups. Callers always recompute both arrays from the
graph rather than patching a single id in the vector DB.

Concurrency boundary
--------------------
Recompute-then-write is not atomic, so two writers for one VRID can interleave and let the staler read win. Two layers stop that.

* ``_vrid_lock`` serialises the writers of one VRID on one event loop of one process: it is keyed by (event loop, VRID), so the
  record consumer's worker-thread loop and the main loop do not exclude each other, and neither do two replicas. It is deliberately
  not a distributed lock: real mutual exclusion across processes needs a lock with a TTL, renewal and fencing tokens, a new failure
  mode (stranded locks, split-brain writers) in exchange for closing one, and the broker cannot serialise it either (a VRID is minted
  during processing and changes on an N:1 split, and Redis Streams has no key affinity).
* The store's conditional write orders the rest. With scope fields on, the sync takes a fence (``stamp_fence``: a time read before the
  graph) and writes its stamp and arrays through ``write_stamped``: per point and atomically, the store keeps a point that a writer with
  a later fence wrote (``scopeFence`` on Qdrant, OpenSearch and Redis, ``computed_at`` on pgvector's group row). The scope rewrite,
  back-fill and sweep write under the same fences, so a sync whose graph read was overtaken by a rewrite on another loop or replica
  cannot narrow the rewrite's stamp, and a held-up rewrite cannot narrow a later sync's.

This matters because a stamp decides what scoped search returns: a stamp that is too narrow hides a record its reader may open, and
nothing lists such a point for repair (it carries the current field version and scope generation), so it would stay wrong until that
record is next synced or its subtree rewritten. What is left: the stale marker (``STALE_SCOPE``) and the first index of new points are
written without a fence (a marker only sends the point to the legacy filter, and a new point has no fence to refuse), and the order of two
fences is only as good as the clocks they come from (pgvector's database clock; host clocks elsewhere, within
``MAX_FENCE_SKEW_MICROS`` of ``scope_rewrite``). With scope fields off the arrays are written unconditionally, as before: they are not on the
scoped read path then, and the per-connector backfill (clear ``vectorMembershipBackfilled`` on the app document) repairs a lost update.
"""
from __future__ import annotations

import asyncio
import inspect
import weakref
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    runtime_checkable,
)

from app import platform_events
from app.config.constants.arangodb import CollectionNames
from app.core.org_context import (
    MissingOrgContext,
    SystemContextNotAllowed,
    current_org_id,
)
from app.services.graph_db.common.utils import ROOT_SCOPED_CONNECTOR_TYPES
from app.services.permissions.mode import (
    graph_serves_scope_fields,
    scope_fields_enabled,
)
from app.services.permissions.projector import ScopeProjector
from app.services.permissions.scope_fields import ScopeFields
from app.services.vector_db import membership_seq
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db.errors import OrgRequired
from app.services.vector_db.filters import org_for_filter

if TYPE_CHECKING:
    import logging

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


@runtime_checkable
class CollectionLocator(Protocol):
    """Where a virtual record's points live.

    Declared here, by the consumer, rather than in the strategy layer: this
    module must not depend on *how* collection names are chosen, only on being
    told which ones to write to. ``VirtualRecordCollectionLocator`` in
    ``collection_locator.py`` satisfies it structurally.
    """

    def collections_for_records(
        self, records: Sequence[Mapping[str, Any]]
    ) -> Sequence[str]:
        """Collections holding points for these graph records. Pure and sync.

        Callers pass the documents membership resolution already fetched, so
        this costs no extra round trip.
        """
        ...

    async def all_collections(
        self, *, fresh: bool = False, strict: bool = False
    ) -> Sequence[str]:
        """Every managed collection.

        ``fresh=True`` asks for an uncached view; delete paths use it, because
        acting on a stale enumeration leaves points in collections it missed.
        ``strict=True`` makes a failed enumeration raise rather than come back
        empty, so a delete can tell "nothing managed" from "could not tell".

        The only correct target when a VRID has no graph record left to
        resolve from — which is exactly when deleting everywhere is safe: a
        VRID still shared with a live record would have taken the per-record
        path instead.
        """
        ...


_cv_connector_ids: ContextVar[tuple[str, ...]] = ContextVar(
    "vector_connector_ids", default=()
)
_cv_record_group_ids: ContextVar[tuple[str, ...]] = ContextVar(
    "vector_record_group_ids", default=()
)
_cv_root_record_group_ids: ContextVar[tuple[str, ...]] = ContextVar(
    "vector_root_record_group_ids", default=()
)

_RECORD_GROUPS_PREFIX = f"{CollectionNames.RECORD_GROUPS.value}/"

_MAX_GROUP_ROOT_DEPTH = 20  # cycle guard; real hierarchies are 1-2 deep


_cv_scope: ContextVar[ScopeFields | None] = ContextVar("vector_scope_fields", default=None)

#: Marks a point whose scope fields must be recomputed (the projection failed, or the point's records changed under it): it
#: has no exact stamp, so it stays on the legacy filter, and `version` 0 makes the back-fill redo it.
STALE_SCOPE = ScopeFields.stale()


@dataclass(frozen=True)
class BoundMembership:
    """What one first-index run bound onto the points it writes, and what it holds to skip the resync after them.

    ``sync_token`` is the token the run opened at the mint and ``refused_mark`` the mark it read before opening; with either missing
    the run cannot skip. The rest is the resolved state the points were written with: the resync skips only when the graph, read again,
    gives the same."""

    vrid: str
    org_id: str | None
    connector_ids: tuple[str, ...]
    record_group_ids: tuple[str, ...]
    root_record_group_ids: tuple[str, ...]
    complete: bool
    roots_resolved: bool
    scope: ScopeFields | None
    sync_token: str | None
    refused_mark: str | None


_cv_bound: ContextVar[BoundMembership | None] = ContextVar("vector_bound_membership", default=None)


def current_bound() -> BoundMembership | None:
    return _cv_bound.get()


def set_membership_context(
    connector_ids: Sequence[str],
    record_group_ids: Sequence[str],
    root_record_group_ids: Sequence[str] = (),
    scope: ScopeFields | None = None,
    bound: BoundMembership | None = None,
) -> tuple[Token, Token, Token, Token, Token]:
    return (
        _cv_connector_ids.set(tuple(connector_ids)),
        _cv_record_group_ids.set(tuple(record_group_ids)),
        _cv_root_record_group_ids.set(tuple(root_record_group_ids)),
        _cv_scope.set(scope),
        _cv_bound.set(bound),
    )


def reset_membership_context(tokens: tuple[Token, ...]) -> None:
    _cv_connector_ids.reset(tokens[0])
    _cv_record_group_ids.reset(tokens[1])
    if len(tokens) > 2:
        _cv_root_record_group_ids.reset(tokens[2])
    if len(tokens) > 3:
        _cv_scope.reset(tokens[3])
    if len(tokens) > 4:
        _cv_bound.reset(tokens[4])


def vector_point_payload(metadata: dict, page_content: str) -> dict[str, Any]:
    """Build a VectorPoint payload including current VRID membership (and the scope fields, when they are written)."""
    payload: dict[str, Any] = {
        "page_content": page_content,
        "metadata": metadata,
        CONNECTOR_IDS_FIELD: list(_cv_connector_ids.get()),
        RECORD_GROUP_IDS_FIELD: list(_cv_record_group_ids.get()),
        ROOT_RECORD_GROUP_IDS_FIELD: list(_cv_root_record_group_ids.get()),
    }
    scope = _cv_scope.get()
    if scope is not None:
        payload.update(scope.to_payload())
    return payload


# Membership writes are read-graph → recompute → overwrite. Two concurrent writers for one VRID on one loop would otherwise let the
# staler read win and drop an instance permanently; across loops and replicas only the fenced write (``write_stamped``) orders them.
# Locks are weakly held so the map does not grow with every VRID ever touched; a caller keeps its lock alive for the duration of the
# critical section.
_vrid_locks: "weakref.WeakValueDictionary[tuple[int, str], asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)

# A held lock blocks every later write for that VRID, so the critical section is
# bounded rather than trusting every graph/vector call to time out on its own.
# On expiry membership is left stale — the post-index resync and subsequent
# events re-apply it — which is strictly better than stalling the VRID forever.
# Cap on simultaneous graph calls when resolving one VRID's membership.
MEMBERSHIP_RESOLVE_CONCURRENCY = 32

# Records whose org is read in one query.
OWNER_READ_BATCH = 500

MEMBERSHIP_LOCK_TIMEOUT_SECONDS = 120

# Ceiling on VRIDs rewritten by a single batched membership write. Bounds how
# many locks one writer holds at once, and keeps the id list in the filter well
# inside any provider's query-size limits.
MEMBERSHIP_WRITE_BATCH_SIZE = 200

# Deleting points is irreversible, and "no records remain" can be a stale read on
# a cluster whose followers lag the commit that published this event. One
# confirming re-read after a short pause costs nothing on a genuine delete and
# turns a lagging replica from data loss into a no-op.
EMPTY_CONFIRM_DELAY_SECONDS = 0.5


def _vrid_lock(virtual_record_id: str) -> asyncio.Lock:
    """Get-or-create the lock for a VRID on the running event loop.

    No guard lock is needed: there is no await between the lookup and the insert,
    so this is atomic on a single-threaded event loop.

    The key includes the loop id because indexing runs some work on the record
    consumer's worker-thread loop and some on the main loop. An ``asyncio.Lock``
    binds to the first loop that awaits it and raises on any other, so a single
    shared lock per VRID would turn a cross-loop call into a hard error. Locks
    are per (loop, VRID): each loop serialises its own writers; a writer on
    another loop or replica is ordered only by the fenced write.
    """
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    key = (loop_id, virtual_record_id)
    lock = _vrid_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _vrid_locks[key] = lock
    return lock


def _record_key(item: Any) -> Optional[str]:
    if isinstance(item, str) and item:
        return item
    if isinstance(item, dict):
        key = item.get("_key") or item.get("id")
        return str(key) if key else None
    return None


def remaining_record_keys(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    keys: list[str] = []
    seen: set[str] = set()
    for item in raw:
        key = _record_key(item)
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def of_other_org(doc: Any, org_id: str) -> bool:  # noqa: ANN401
    """A record document that names another org. One naming none is kept: that errs towards keeping points."""
    owner = doc.get("orgId") if isinstance(doc, dict) else None
    return bool(owner) and owner != org_id


async def own_record_keys(graph_provider, virtual_record_id: str, org_id: str) -> list[str]:  # noqa: ANN001
    """Keys of the records on this VRID that belong to ``org_id`` (raises when the graph cannot answer).

    A VRID can be shared by two orgs; an org whose own records are gone must delete its own points
    even while the other org's record keeps the VRID alive in the graph.
    """
    keys = remaining_record_keys(
        await graph_provider.get_records_by_virtual_record_id(virtual_record_id, raise_on_error=True)
    )
    # Content shared by a thousand records is deleted a record at a time, each delete asking about all of them:
    # one read per record fills the graph's connection pool and fails every other query.
    owners: dict[str, dict] = {}
    for start in range(0, len(keys), OWNER_READ_BATCH):
        rows = await graph_provider.get_nodes_by_field_in(
            CollectionNames.RECORDS.value, "id", keys[start:start + OWNER_READ_BATCH],
            return_fields=["id", "orgId"], raise_on_error=True,
        )
        owners.update({row["id"]: row for row in rows})
    return [k for k in keys if not of_other_org(owners.get(k), org_id)]


def _add_unique(values: list[str], seen: set[str], candidate: Any) -> None:
    if not candidate:
        return
    value = str(candidate)
    if value and value not in seen:
        seen.add(value)
        values.append(value)


def _connector_id_from_record(record: Any) -> Optional[str]:
    if record is None:
        return None
    if isinstance(record, dict):
        return record.get("connectorId") or record.get("connector_id")
    return getattr(record, "connector_id", None) or getattr(record, "connectorId", None)


def _record_group_id_from_record(record: Any) -> Optional[str]:
    if record is None:
        return None
    if isinstance(record, dict):
        return record.get("recordGroupId") or record.get("record_group_id")
    return getattr(record, "record_group_id", None) or getattr(
        record, "recordGroupId", None
    )


def record_group_id_from_edge(edge: dict) -> Optional[str]:
    """Group id for a ``belongsTo`` edge, or None if it points somewhere else.

    Collections (connector type "KB") deliberately yield None. Their records
    carry no ``recordGroupId`` and their ``belongsTo`` edge targets
    ``apps/<kbId>`` rather than a record group, because a Collection has no
    container below itself — the Collection *is* the container, and its id is
    already in ``connectorIds``.

    So an all-Collection VRID ends up with an empty ``recordGroupIds``, and that
    is the intended state, not a backfill that missed it. Anything filtering by
    container has to read ``connectorIds`` for Collections. Do not widen this to
    accept ``apps/`` targets without changing that contract first.
    """
    to_id = edge.get("_to") or ""
    if isinstance(to_id, str) and to_id.startswith(_RECORD_GROUPS_PREFIX):
        return to_id[len(_RECORD_GROUPS_PREFIX):]
    return None


def _is_root_scoped(record: Any) -> bool:
    """Whether this record's connector filters by group root rather than by
    every descendant group. Read off the record so it costs no extra query."""
    if record is None:
        return False
    if isinstance(record, dict):
        name = record.get("connectorName") or record.get("connector_name")
    else:
        name = getattr(record, "connector_name", None)
        name = getattr(name, "value", name)
    return bool(name) and str(name).upper() in ROOT_SCOPED_CONNECTOR_TYPES


def _root_record_group_id_from_record(record: Any) -> Optional[str]:
    if record is None:
        return None
    if isinstance(record, dict):
        return record.get("rootRecordGroupId") or record.get("root_record_group_id")
    return getattr(record, "root_record_group_id", None) or getattr(
        record, "rootRecordGroupId", None
    )


def _record_group_id_from_edge(edge: dict) -> Optional[str]:
    """Group id for a ``belongsTo`` edge, or None if it points somewhere else.

    Collections (connector type "KB") deliberately yield None. Their records
    carry no ``recordGroupId`` and their ``belongsTo`` edge targets
    ``apps/<kbId>`` rather than a record group, because a Collection has no
    container below itself — the Collection *is* the container, and its id is
    already in ``connectorIds``.

    So an all-Collection VRID ends up with an empty ``recordGroupIds``, and that
    is the intended state, not a backfill that missed it. Anything filtering by
    container has to read ``connectorIds`` for Collections. Do not widen this to
    accept ``apps/`` targets without changing that contract first.
    """
    to_id = edge.get("_to") or ""
    if isinstance(to_id, str) and to_id.startswith(_RECORD_GROUPS_PREFIX):
        return to_id[len(_RECORD_GROUPS_PREFIX):]
    return None


async def _derive_group_root(
    graph_provider, group_id: str, cache: dict[str, Optional[str]]
) -> Optional[str]:
    """Walk a group's ``belongsTo`` chain up to the group with no parent.

    Records written before ``rootRecordGroupId`` existed have no stored value,
    so the backfill derives it from the edges rather than needing a re-sync.
    """
    if not group_id:
        return None
    if group_id in cache:
        return cache[group_id]

    current = group_id
    seen = {current}
    reached_root = False
    for _ in range(_MAX_GROUP_ROOT_DEPTH):
        try:
            # raising: a provider that answers a failed read with [] would otherwise read as "no parent", a root
            edges = await graph_provider.get_edges_from_node(
                f"{_RECORD_GROUPS_PREFIX}{current}", CollectionNames.BELONGS_TO.value, raise_on_error=True
            )
        except Exception:
            # Abort, not "arrived": on the first hop `current` is still the
            # group we started from, and returning it would publish a thread
            # group as its own root. Container filtering drops a root-scoped
            # connector's descendants, so such a value matches nothing and the
            # record disappears from search with nothing to notice it. None
            # tells the caller the walk failed, so it leaves the stored root
            # alone rather than overwriting it.
            return None
        parent = None
        if isinstance(edges, (list, tuple)):
            for edge in edges:
                if isinstance(edge, dict):
                    candidate = _record_group_id_from_edge(edge)
                    if candidate and candidate not in seen:
                        parent = candidate
                        break
        if parent is None:
            # No unseen parent: either a genuine root, or a cycle. A cycle means
            # the hierarchy is malformed, and guessing a root from it is the
            # same silent-loss risk as above.
            reached_root = not _has_parent_edge(edges, seen)
            break
        seen.add(parent)
        current = parent

    if not reached_root:
        return None
    cache[group_id] = current
    return current


def _has_parent_edge(edges: Any, seen: set) -> bool:
    """Whether the node had a parent at all, as opposed to none to follow.

    Distinguishes a genuine root (no parent edge) from a cycle (a parent edge
    pointing back into the path already walked).
    """
    if not isinstance(edges, (list, tuple)):
        return False
    return any(
        isinstance(edge, dict) and _record_group_id_from_edge(edge) in seen
        for edge in edges
    )


@dataclass(frozen=True)
class VirtualRecordState:
    """Everything the graph knows about one VRID, resolved in a single pass.

    ``records`` is carried alongside the two id arrays because resolving them
    already fetches every record document. A caller that needs to know which
    collections a VRID occupies maps these through the active strategy — a pure
    function over data already in hand, rather than a second graph walk.
    """

    connector_ids: list[str]
    record_group_ids: list[str]
    records: list[Any]
    #: False when the graph did not return a document for every record key it
    #: reported for this VRID: the read failed (see ``read_error``) or the record
    #: was deleted meanwhile. A shorter ``records`` list makes a collection look
    #: abandoned when it is not, so destructive callers must refuse to act on it.
    complete: bool = True
    #: The first record read that failed, when one did; None when every missing
    #: document is a record that is gone. A sync raises it so its caller retries.
    read_error: Exception | None = None
    #: Root of each record's group chain; empty for connectors that don't set it.
    root_record_group_ids: list[str] = field(default_factory=list)
    #: False when a root had to be derived from the graph and that walk failed.
    #: Separate from ``complete``, which gates the destructive path: here the
    #: records read fine, only the root is missing, and writing the array anyway
    #: would replace a good root with an empty one on a transient graph error.
    roots_resolved: bool = True


@dataclass(frozen=True)
class RecordMembership:
    """One record's connector, record groups (its own first, then shared ones) and group root."""

    connector_id: Optional[str]
    record_group_ids: tuple[str, ...]
    root_record_group_id: Optional[str]
    #: False when the root had to be derived from the graph and that walk failed.
    root_resolved: bool = True


async def record_membership(
    graph_provider: Any, record: Any, belongs_to_edges: Any, root_cache: dict[str, Optional[str]],  # noqa: ANN401
) -> RecordMembership:
    """The membership one record contributes, from its document and its ``belongsTo`` edges.
    ``root_cache`` is shared across the records of one pass, so a group root is walked once."""
    own_group = _record_group_id_from_record(record)
    groups: list[str] = []
    seen: set[str] = set()
    _add_unique(groups, seen, own_group)
    for edge in belongs_to_edges if isinstance(belongs_to_edges, (list, tuple)) else ():
        if isinstance(edge, dict):
            _add_unique(groups, seen, record_group_id_from_edge(edge))
    root = _root_record_group_id_from_record(record)
    resolved = True
    if not root and own_group and _is_root_scoped(record):
        root = await _derive_group_root(graph_provider, own_group, root_cache)
        resolved = root is not None
    return RecordMembership(_connector_id_from_record(record), tuple(groups), root, resolved)


async def resolve_vector_membership(
    graph_provider,
    virtual_record_id: str,
    current_record: Any = None,
) -> tuple[list[str], list[str]]:
    """Return unique ``connectorIds`` and ``recordGroupIds`` for a VRID.

    Thin view over :func:`resolve_virtual_record_state` for callers that only
    need the membership arrays.
    """
    state = await resolve_virtual_record_state(
        graph_provider, virtual_record_id, current_record
    )
    return state.connector_ids, state.record_group_ids


async def resolve_virtual_record_state(
    graph_provider,
    virtual_record_id: str,
    current_record: Any = None,
    org_id: str | None = None,
    alongside: Callable[[list[str]], Awaitable[object]] | None = None,
) -> VirtualRecordState:
    """Resolve a VRID's membership arrays and the records they came from.

    With ``org_id`` only that org's records count (the others' are ignored).

    ``recordGroupIds`` come from ``belongsTo`` → ``recordGroups`` (primary plus
    shared-with-me), not the scalar ``recordGroupId`` alone.
    """
    connector_ids: list[str] = []
    record_group_ids: list[str] = []
    root_record_group_ids: list[str] = []
    seen_connectors: set[str] = set()
    seen_groups: set[str] = set()
    seen_roots: set[str] = set()
    root_cache: dict[str, Optional[str]] = {}
    roots_resolved = True
    read_errors: list[Exception] = []

    record_keys: list[str] = []
    docs: list[Any] = []
    if virtual_record_id:
        # Raising: `complete` below compares what resolved against
        # `record_keys`, so a failed read here makes it 0 == 0 -- true, on the
        # one failure it exists to catch. Every fail-closed check downstream
        # reads that flag.
        raw = await graph_provider.get_records_by_virtual_record_id(
            virtual_record_id, raise_on_error=True
        )
        record_keys = remaining_record_keys(raw)

    if record_keys:
        # Fan out rather than walking record-by-record: a deduped VRID otherwise
        # costs 1 + 2N serial round trips, and the backfill pays that per VRID for
        # every record in the corpus. Results are consumed in key order so the
        # resulting arrays stay deterministic.
        # Bounded: record_keys is every record sharing this content, so a piece
        # of boilerplate duplicated across the corpus would otherwise open 2N
        # simultaneous graph calls and saturate the connection pool for
        # everything else — and the backfill repeats it for every VRID.
        semaphore = asyncio.Semaphore(MEMBERSHIP_RESOLVE_CONCURRENCY)

        async def _get_document(key: str) -> dict[str, Any] | None:
            async with semaphore:
                try:
                    return await graph_provider.get_document(
                        key, CollectionNames.RECORDS.value, raise_on_error=True
                    )
                except Exception as exc:
                    # Kept, not raised: the state is incomplete either way, and each caller decides what a failed read means to it.
                    read_errors.append(exc)
                    return None

        async def _get_edges(key: str):
            async with semaphore:
                # raising: a failed read is not "no groups", which would drop real members from the point
                return await graph_provider.get_edges_from_node(
                    f"{CollectionNames.RECORDS.value}/{key}",
                    CollectionNames.BELONGS_TO.value,
                    raise_on_error=True,
                )

        # ``alongside`` (the scope projector's read of the same records' ancestry) runs in the same gather, so a sync that also stamps
        # waits for one read, not two in a row. It handles its own failure.
        docs, edge_lists, _ = await asyncio.gather(
            asyncio.gather(*(_get_document(key) for key in record_keys)),
            asyncio.gather(*(_get_edges(key) for key in record_keys)),
            alongside(list(record_keys)) if alongside is not None else asyncio.sleep(0),
        )
        if org_id:
            kept = [i for i, doc in enumerate(docs) if not of_other_org(doc, org_id)]
            record_keys = [record_keys[i] for i in kept]
            docs = [docs[i] for i in kept]
            edge_lists = [edge_lists[i] for i in kept]

        for rec, edges in zip(docs, edge_lists):
            one = await record_membership(graph_provider, rec, edges, root_cache)
            _add_unique(connector_ids, seen_connectors, one.connector_id)
            for group in one.record_group_ids:
                _add_unique(record_group_ids, seen_groups, group)
            _add_unique(root_record_group_ids, seen_roots, one.root_record_group_id)
            roots_resolved = roots_resolved and one.root_resolved

    if not connector_ids and current_record is not None:
        _add_unique(
            connector_ids, seen_connectors, _connector_id_from_record(current_record)
        )
        current_group = _record_group_id_from_record(current_record)
        _add_unique(record_group_ids, seen_groups, current_group)
        current_root = _root_record_group_id_from_record(current_record)
        if not current_root and current_group and _is_root_scoped(current_record):
            current_root = await _derive_group_root(
                graph_provider, current_group, root_cache
            )
            if current_root is None:
                roots_resolved = False
        _add_unique(root_record_group_ids, seen_roots, current_root)

    # Only documents the graph actually returned: a None from a failed
    # get_document must not reach a strategy as if it were a record.
    resolved = [doc for doc in docs if isinstance(doc, dict)]
    return VirtualRecordState(
        connector_ids=connector_ids,
        record_group_ids=record_group_ids,
        root_record_group_ids=root_record_group_ids,
        roots_resolved=roots_resolved,
        records=resolved,
        # A key that resolved to nothing is either a read that failed or a
        # record deleted mid-flight. Neither is safe to read as "no record
        # here" on a destructive path, so both count as incomplete.
        complete=len(resolved) == len(record_keys),
        read_error=read_errors[0] if read_errors else None,
    )


def records_of_state(state: VirtualRecordState) -> dict[str, str]:
    """`record id -> app id` of the records a VRID stands for."""
    out: dict[str, str] = {}
    for doc in state.records:
        key, app = _record_key(doc), _connector_id_from_record(doc)
        if key and app:
            out[key] = app
    return out


async def scope_fields_for_state(
    graph_provider: IGraphDBProvider, state: VirtualRecordState, org_id: str, logger: logging.Logger | None = None,
    projector: ScopeProjector | None = None,
) -> ScopeFields:
    """The scope fields of the point a VRID's records stand for, computed from the graph (never from a viewer). Any
    failure, an incomplete read, or no records: `STALE_SCOPE`, which keeps the point on the legacy filter and is redone.
    Refused records are counted (`pipeshub_scope_fields_refused_total`); their point is `legacy`, never container."""
    records = records_of_state(state)
    if not records or not state.complete or (projector is None and not graph_serves_scope_fields(graph_provider)):
        return STALE_SCOPE
    try:
        projector = projector or ScopeProjector(graph_provider.permission_stamp_graph())
        fields, outcomes = await projector.project_virtual_record(org_id, records)
    except Exception as exc:
        platform_events.emit("permission.scope_fields.failed", stage="membership")
        if logger is not None:
            logger.warning("Scope fields not computed (the point stays on the legacy filter): %s", type(exc).__name__)
        return STALE_SCOPE
    for p in outcomes:
        if p.refused:
            platform_events.emit("permission.scope_fields.refused", reason=p.reason.split(":", 1)[-1].strip()[:60])
    return fields


async def scope_fields_for_states(
    graph_provider: IGraphDBProvider, states: Mapping[str, VirtualRecordState], org_id: str, logger: logging.Logger | None = None,
) -> dict[str, ScopeFields]:
    """`scope_fields_for_state` for a page of virtual records with one projector: the app and the ancestry of the whole page are read in one round trip
    for the whole page, never once per record. A failed read stales the page (each point stays on the legacy filter and is redone)."""
    out = dict.fromkeys(states, STALE_SCOPE)
    batch = {v: records_of_state(st) for v, st in states.items() if st.complete}
    batch = {v: r for v, r in batch.items() if r}
    if not batch or not graph_serves_scope_fields(graph_provider):
        return out
    try:
        projected = await ScopeProjector(graph_provider.permission_stamp_graph()).project_virtual_records(org_id, batch)
    except Exception as exc:
        platform_events.emit("permission.scope_fields.failed", stage="membership")
        if logger is not None:
            logger.warning("Scope fields not computed for %d virtual records (their points stay on the legacy filter): %s",
                           len(batch), type(exc).__name__)
        return out
    for v, (fields, outcomes) in projected.items():
        for p in outcomes:
            if p.refused:
                platform_events.emit("permission.scope_fields.refused", reason=p.reason.split(":", 1)[-1].strip()[:60])
        out[v] = fields
    return out


def scope_org_id() -> str | None:
    """The org the scope fields are computed for: the ambient one. None when none is bound (the caller then writes `STALE_SCOPE`)."""
    try:
        return current_org_id()
    except (MissingOrgContext, SystemContextNotAllowed):
        platform_events.emit("permission.scope_fields.failed", stage="no_org")
        return None


_MAX_ORGS_PER_VIRTUAL_RECORD = 50  # a shared record is held by a handful of orgs at most


_ORG_KEY = "orgId"  # the key inside a point's metadata; a constant so the direct-read ratchet sees a deliberate read


async def orgs_holding_points(vector_db, collections: Sequence[str], virtual_record_id: str) -> set[str]:  # noqa: ANN001
    """The orgs that hold points of this virtual record, read from the points themselves (a read, one scroll per org found).

    For a pass with no org bound that must still reach every owner of the record's points, and only those. A store that keeps each
    org's points apart (pgvector) refuses a read that names no org: there the answer is about the bound org alone, and with none
    bound the refusal is raised.
    """
    orgs: set[str] = set()
    while len(orgs) < _MAX_ORGS_PER_VIRTUAL_RECORD:
        filt = await vector_db.filter_collection(
            must={"virtualRecordId": virtual_record_id}, **({"must_not": {"orgId": sorted(orgs)}} if orgs else {})
        )
        found = None
        for name in collections:
            try:
                page = await vector_db.scroll(collection_name=name, scroll_filter=filt, limit=1, with_payload=["metadata.orgId"])
            except OrgRequired:
                bound = org_for_filter()
                filt = await vector_db.filter_collection(must={"virtualRecordId": virtual_record_id, "orgId": bound})
                return {bound} if [n for n in collections if await vector_db.count_points(n, filt)] else set()
            points = list(getattr(page, "points", None) or [])
            if points:
                found = ((points[0].payload or {}).get("metadata") or {}).get(_ORG_KEY)
                break
        if not found:
            break
        orgs.add(found)
    return orgs


@dataclass(frozen=True)
class StampFence:
    """The time taken just before the graph read a stamp is computed from. A store's conditional write refuses it on a point a writer that read
    the graph later has written (`generation_fence`: Qdrant, OpenSearch, Redis; `computed_at` on pgvector's group row)."""

    at: datetime

    @property
    def micros(self) -> int:
        return int(self.at.timestamp() * 1_000_000)


async def stamp_fence(vector_db) -> StampFence:  # noqa: ANN001
    """The store's clock where it has one a client can ask (pgvector's `fence_time`), this host's otherwise: every writer of a store's stamps
    measures its fence in the same clock, so the order of two reads of the graph is the order of their fences (`MAX_FENCE_SKEW_MICROS` bounds
    the skew between hosts for the stores without a clock)."""
    if getattr(type(vector_db), "fence_time", None) is None:
        return StampFence(datetime.now(UTC))
    return StampFence(await vector_db.fence_time())


def fenced_by_time(vector_db) -> bool:  # noqa: ANN001
    return "computed_at" in inspect.signature(vector_db.update_payload_by_ids).parameters


def fence_extra(vector_db, fence: int | None, at: datetime | None) -> dict[str, Any]:  # noqa: ANN001
    """The keyword a store's conditional write takes: ``fence`` where it has `generation_fence`, ``computed_at`` on a store whose fence is the
    time on its group row. Empty for a store with neither (or a ``fence`` of None on a generation store): the write is unconditional."""
    if getattr(vector_db, "generation_fence", False) is True:
        return {"fence": fence} if fence is not None else {}
    if at is not None and fenced_by_time(vector_db):
        return {"computed_at": at}
    return {}


async def write_stamped(
    vector_db, collections: Sequence[str], virtual_record_ids: str | Sequence[str], org_id: str, payload: dict[str, Any],  # noqa: ANN001
    fence: StampFence | None,
) -> None:
    """Merge ``payload`` into this org's points of these virtual records, in each collection: the one write of a payload that carries a stamp
    from the sync. With ``fence`` it is conditional, per point and atomically in the store: a point a writer with a later fence wrote keeps
    that writer's fields (no error), so a sync whose graph read was overtaken by a scope rewrite cannot narrow the rewrite's stamp."""
    filt = await vector_db.filter_collection(must={"orgId": org_id, "virtualRecordId": virtual_record_ids})
    extra = fence_extra(vector_db, fence.micros, fence.at) if fence is not None else {}
    ids = [virtual_record_ids] if isinstance(virtual_record_ids, str) else list(virtual_record_ids)
    # inside a caller's bump (every caller today) this sends nothing
    async with membership_seq.bump_before_write(ids):
        for name in collections:
            await vector_db.set_payload(name, payload, filt, **extra)


async def write_scope_fields(
    vector_db, collections: Sequence[str], virtual_record_ids: Sequence[str], fields: ScopeFields, org_id: str | None,  # noqa: ANN001
    fence: StampFence | None = None,
) -> None:
    """Write the scope keys (and only those) of the points of these virtual records. Matches this organisation's points when one is
    known; the membership arrays are written by their own call, with their own filter, exactly as without scope fields.

    With no org (the caller then writes ``STALE_SCOPE``, which invalidates a stamp) the write goes to each org that holds points of
    these records, found from the points: every write names an org, and no point of another record is touched.

    ``fence``: the write is conditional (`write_stamped`); a stamp computed from the graph carries one, the stale marker need not.
    """
    ids = list(virtual_record_ids)
    if org_id:
        orgs = [org_id]
    else:
        found: set[str] = set()
        for vrid in ids:
            found |= await orgs_holding_points(vector_db, collections, vrid)
        orgs = sorted(found)
    if not orgs:
        return
    # the bump comes before the first write; with no org bound, a refused bump's mark is written in each org that holds points
    async with membership_seq.bump_before_write(ids, orgs=None if org_id else orgs):
        for org in orgs:
            await write_stamped(vector_db, collections, ids, org, fields.to_payload(), fence)


async def mark_scope_stale(vector_db, locator: CollectionLocator, virtual_record_id: str, logger) -> None:  # noqa: ANN001
    """With scope fields on, a sync that wrote nothing (no connector, no collection) must not leave a stamp that may be wrong: put the
    stale marker on the points in every collection. Best effort; a failure is logged and the point keeps what it had."""
    if not scope_fields_enabled():
        return
    try:
        await write_scope_fields(vector_db, await locator.all_collections(fresh=True), [virtual_record_id], STALE_SCOPE, scope_org_id())
    except Exception as exc:
        platform_events.emit("permission.scope_fields.failed", stage="marker")
        if logger is not None:
            logger.error("could not mark the scope fields of %s stale: %s", virtual_record_id, type(exc).__name__)


@asynccontextmanager
async def vrid_write_locks(
    virtual_record_ids: Sequence[str],
) -> AsyncIterator[list[str]]:
    """Hold every one of these VRIDs' write locks across the whole block.

    Yields the deduplicated ids actually locked.

    Recompute-then-write is only atomic if the *read* is inside the lock too.
    This exists so a caller can re-read, recompute and write as one critical
    section; :func:`write_membership_batch_locked` is only the write half, and a
    caller that computed from a snapshot taken before entering has closed
    nothing.

    Sorted, for the reason AB/BA deadlocks exist: two overlapping batches taking
    {A,B} and {B,A} in arrival order wedge each other until the timeout expires.

    The timeout covers the whole block rather than acquisition alone: a caller
    that hangs mid-read would otherwise hold every lock in the batch until its
    own network timeout, and each of those VRIDs' per-record writes queues
    behind it.

    Not reentrant. :func:`sync_vector_membership` and
    :func:`rewrite_or_delete_virtual_record` both take a VRID's lock, so calling
    either from inside this block deadlocks until the timeout expires — resolve
    orphans after it.
    """
    ordered = sorted({v for v in virtual_record_ids if v})
    async with asyncio.timeout(MEMBERSHIP_LOCK_TIMEOUT_SECONDS):
        async with AsyncExitStack() as stack:
            for virtual_record_id in ordered:
                await stack.enter_async_context(_vrid_lock(virtual_record_id))
            yield ordered


async def write_membership_batch_locked(
    vector_db,
    collection_name: str,
    virtual_record_ids: Sequence[str],
    remaining_connector_ids: Sequence[str],
    remaining_record_group_ids: Optional[Sequence[str]],
    logger,
) -> None:
    """Write one membership pair onto every point of many VRIDs, in one call.

    The caller must already hold each VRID's lock via :func:`vrid_write_locks`,
    and must have read the values being written inside that same block. This
    half does not lock: it cannot, because the read it has to protect happened
    before it was called.

    Connector deletion strips the same ids from every shared VRID, so the VRIDs
    whose arrays reduce to the same value can be rewritten together. One call
    per *distinct resulting pair* instead of one per VRID is the difference
    between a round trip per deduplicated record and a handful for the pass.

    ``remaining_record_group_ids`` is ``None`` when the caller has nothing to
    say about groups, which leaves that field untouched rather than blanking it.
    """
    ordered = sorted({v for v in virtual_record_ids if v})
    if not ordered or vector_db is None or not collection_name:
        return

    async with membership_seq.bump_before_write(ordered):
        payload: dict[str, Any] = {CONNECTOR_IDS_FIELD: list(remaining_connector_ids)}
        if remaining_record_group_ids is not None:
            payload[RECORD_GROUP_IDS_FIELD] = list(remaining_record_group_ids)
        filter_org = org_for_filter()
        if scope_fields_enabled():
            # the points lost records, so whatever they were stamped with may admit through a record that is gone; the next
            # sync or the back-fill recomputes it. In the same write as the arrays when it is for the same org (one round trip, and
            # no point ever holds the new arrays beside the old stamp); else first, so a failure after it leaves the marker.
            scope_org = scope_org_id()
            if scope_org == filter_org:
                payload.update(STALE_SCOPE.to_payload())
            else:
                await write_scope_fields(vector_db, [collection_name], ordered, STALE_SCOPE, scope_org)

        filt = await vector_db.filter_collection(must={"orgId": filter_org, "virtualRecordId": ordered})
        # refresh: the connector purge re-reads the matched set after each write to
        # decide when it is done, so a rewritten point must stop matching
        # immediately. Per-record membership writes do not pass it.
        await vector_db.set_payload(collection_name, payload, filt, refresh=True)

    if logger is not None:
        logger.debug(
            "Rewrote membership for %d virtual record(s) in %s "
            "(%d connectorIds, %s recordGroupIds)",
            len(ordered),
            collection_name,
            len(remaining_connector_ids),
            "unchanged" if remaining_record_group_ids is None
            else len(remaining_record_group_ids),
        )


async def sync_vector_membership(
    vector_db,
    locator: CollectionLocator,
    graph_provider,
    virtual_record_id: str,
    logger,
    *,
    expected: BoundMembership | None = None,
    written_collection: str | None = None,
) -> None:
    """Recompute both arrays from graph and merge them onto all chunks of a VRID.

    ``expected`` is what a first-index run bound onto the points it just wrote, and ``written_collection`` the collection it wrote
    them to: when the graph, read again, gives exactly that and the run's token still holds (see ``membership_seq``), nothing is
    written."""
    if not virtual_record_id or vector_db is None or locator is None:
        return
    lock = _vrid_lock(virtual_record_id)
    async with asyncio.timeout(MEMBERSHIP_LOCK_TIMEOUT_SECONDS):
        async with lock:
            await _sync_vector_membership_locked(
                vector_db, locator, graph_provider, virtual_record_id, logger,
                expected=expected, written_collection=written_collection,
            )


def _bound_state_unchanged(
    expected: BoundMembership, state: VirtualRecordState, collections: list[str], scope: ScopeFields | None, org_id: str,
    vrid: str, written_collection: str | None,
) -> bool:
    """Whether the graph, read again, gives what the run wrote its points with, and the one collection it wrote them to is the only
    one the sync would write: then the sync would change nothing."""
    if expected.vrid != vrid or not written_collection or collections != [written_collection]:
        return False
    if expected.org_id is None or expected.org_id != org_id or not (expected.complete and state.complete):
        return False
    if not (expected.roots_resolved and state.roots_resolved):
        return False
    if (
        sorted(state.connector_ids) != sorted(expected.connector_ids)
        or sorted(state.record_group_ids) != sorted(expected.record_group_ids)
        or sorted(state.root_record_group_ids) != sorted(expected.root_record_group_ids)
    ):
        return False
    if scope is None or expected.scope is None:
        return scope is None and expected.scope is None
    return scope == expected.scope and scope.trusted


async def _resync_may_be_skipped(
    expected: BoundMembership, state: VirtualRecordState, collections: list[str], scope: ScopeFields | None, org_id: str,
    vrid: str, written_collection: str | None, logger,  # noqa: ANN001
) -> bool:
    """The skip decision of a first-index run: the resolved state equals what it wrote, no refused bump has moved the mark since it
    read it, and its token still holds (the confirm is a write that fails on a store that refuses writes). Every doubt answers False
    and counts its outcome; True is counted ``skipped``. Nothing is written by a skip, so it sends no bump."""
    count = membership_seq.membership_resync.inc
    if expected.sync_token is None or expected.refused_mark is None or not membership_seq.resync_skip_enabled():
        count("not_opened")
        return False
    if not _bound_state_unchanged(expected, state, collections, scope, org_id, vrid, written_collection):
        count("differs")
        return False
    # The token first, the mark after it: a refused bump anywhere moves the mark before its writer writes anything, so a mark that still
    # equals the one this run read, read after the confirm, means no refused bump landed before the decision. (Read before the confirm,
    # a refused bump could land between the two reads.)
    try:
        async with asyncio.timeout(membership_seq.STORE_CALL_TIMEOUT_S):
            confirmed = await membership_seq.membership_seq().confirm_token(vrid, expected.sync_token)
    except Exception:
        count("store_unknown")
        return False
    if not confirmed:
        count("changed")
        return False
    try:
        async with asyncio.timeout(membership_seq.MARK_READ_TIMEOUT_S):
            current = await membership_seq.refused_mark()
    except TimeoutError:
        count("mark_timeout")
        return False
    except Exception:
        count("refused_mark")
        return False
    if current is None or current != expected.refused_mark:
        count("refused_mark")
        return False
    count("skipped")
    if logger is not None:
        logger.debug("Membership of %s unchanged since its write; the resync wrote nothing", vrid)
    return True


async def _sync_vector_membership_locked(
    vector_db,
    locator: CollectionLocator,
    graph_provider,
    virtual_record_id: str,
    logger,
    *,
    expected: BoundMembership | None = None,
    written_collection: str | None = None,
) -> Optional[list[str]]:
    """Body of :func:`sync_vector_membership`; caller already holds the VRID lock.

    Returns the collections written, or None when it declined to write — the
    delete-aware caller uses that to tell "this VRID now lives here and nowhere
    else" apart from "the graph did not give me a usable answer".
    """
    try:
        org_id = org_for_filter()
    except OrgRequired:
        # No org to sync under, but a stamp already on the points may now be wrong: invalidate it via the owners, then fail closed.
        await mark_scope_stale(vector_db, locator, virtual_record_id, logger)
        raise
    # Every write resolves the graph AFTER its bump. A writer without ``expected`` bumps here, then reads. A first-index run's skip check
    # (``expected`` set) reads first and writes and bumps nothing; when that skip is refused, the write path bumps and resolves the graph
    # again, so what it writes is never the pre-bump read. Then a first-index run that confirmed its token and skipped saw no bump before
    # its confirm, so every writer that bumps afterwards resolves the graph after that confirm and cannot persist a state older than the
    # one the run verified; a writer that read the graph before the run's confirm has bumped by then, and the run resyncs instead.
    async with membership_seq.bump_before_write([virtual_record_id] if expected is None else []):
        return await _resolve_and_write_membership(
            vector_db, locator, graph_provider, virtual_record_id, logger, org_id, expected, written_collection
        )


async def _resolve_and_write_membership(
    vector_db,  # noqa: ANN001 - as the functions around it: an IVectorDBService, a graph provider and a logger
    locator: CollectionLocator,
    graph_provider,  # noqa: ANN001
    virtual_record_id: str,
    logger,  # noqa: ANN001
    org_id: str,
    expected: BoundMembership | None,
    written_collection: str | None,
) -> Optional[list[str]]:
    projector: ScopeProjector | None = None
    alongside = None
    ambient: str | None = None
    if scope_fields_enabled() and graph_serves_scope_fields(graph_provider):
        try:
            ambient = current_org_id()
        except (MissingOrgContext, SystemContextNotAllowed):
            ambient = None      # counted where the scope org is read below
        if ambient:
            projector = ScopeProjector(graph_provider.permission_stamp_graph())
            stamper, stamp_org = projector, ambient

            async def alongside(keys: list[str]) -> None:
                await stamper.prefetch(stamp_org, keys)
    # Taken before the graph is read, on the write path only (a first-index run's skip check writes nothing, and its refused skip reads again
    # through this path).
    fence = await stamp_fence(vector_db) if expected is None and scope_fields_enabled() else None
    state = await resolve_virtual_record_state(graph_provider, virtual_record_id, org_id=org_id, alongside=alongside)
    connector_ids, record_group_ids = state.connector_ids, state.record_group_ids

    # A record the graph did not return (a failed read, or one deleted meanwhile) makes the arrays and the stamp partial: writing them
    # would drop real members or keep stale ones, and a stamp from them could be trusted. Write nothing; the point is marked stale.
    if not state.complete:
        if logger is not None:
            logger.warning("Skipping vector membership write for %s: not every record of it could be read", virtual_record_id)
        await mark_scope_stale(vector_db, locator, virtual_record_id, logger)
        if state.read_error is not None:
            # Returning would report a sync that never happened as done; raised, the event is delivered again.
            raise state.read_error
        return None

    # Every record carries a connectorId, so an empty result means the graph
    # returned nothing for this VRID — a lagging read or a record mid-delete, not
    # a record that genuinely belongs to no connector. Writing it would replace
    # good membership with [] and make those points invisible to instance-scoped
    # filters, with nothing to trigger a repair. Same reasoning as the confirming
    # re-read on the delete path.
    if not connector_ids:
        if logger is not None:
            logger.warning(
                "Skipping vector membership write for %s: graph resolved no "
                "connectorIds, which would blank existing membership",
                virtual_record_id,
            )
        await mark_scope_stale(vector_db, locator, virtual_record_id, logger)
        return None

    # Derived from the records just fetched, so under a strategy that splits by
    # org or connector type this rewrites every collection the VRID occupies.
    # Writing only one would leave the others advertising membership the graph
    # no longer agrees with.
    collections = locator.collections_for_records(state.records)
    if not collections:
        if logger is not None:
            logger.warning(
                "Skipping vector membership write for %s: resolved no collections",
                virtual_record_id,
            )
        await mark_scope_stale(vector_db, locator, virtual_record_id, logger)
        return None

    # The org comes first, outside any try: a missing one is a stale stamp (counted), never an unscoped read of the graph.
    scope: ScopeFields | None = None
    filter_org = org_id
    scope_org: str | None = None
    if scope_fields_enabled():
        scope_org = scope_org_id()
        scope = (await scope_fields_for_state(graph_provider, state, scope_org, logger, projector=projector if scope_org == ambient else None)
                 if scope_org else STALE_SCOPE)
    if expected is not None:
        if await _resync_may_be_skipped(
            expected, state, list(collections), scope, filter_org, virtual_record_id, written_collection, logger
        ):
            return list(collections)
        # The skip was refused, and ``state`` was read before any bump. Bump first, then resolve again and write that: a write of the
        # pre-bump read could persist a state older than one a first-index run confirmed between this read and the bump.
        async with membership_seq.bump_before_write([virtual_record_id]):
            return await _resolve_and_write_membership(
                vector_db, locator, graph_provider, virtual_record_id, logger, org_id, None, written_collection
            )
    # One bump, before the first write; the sync's own scope write and its decline paths see it as already sent.
    async with membership_seq.bump_before_write([virtual_record_id]):
        # The stamp rides in the membership write when both name the same org: one round trip per collection, and the arrays and the
        # stamp change together. Otherwise it goes first, with its own org in the filter: a failure after it leaves the new stamp beside
        # the old membership, which the legacy filter reads as it always did.
        together = scope is not None and scope_org == filter_org
        if scope is not None and not together:
            await write_scope_fields(vector_db, collections, [virtual_record_id], scope, scope_org, fence)
        payload: dict[str, Any] = {
            CONNECTOR_IDS_FIELD: connector_ids,
            RECORD_GROUP_IDS_FIELD: record_group_ids,
            **(scope.to_payload() if together and scope is not None else {}),
        }
        # set_payload merges, so omitting the key leaves whatever root is already
        # there. Writing the array we resolved would replace a good root with an
        # empty one, and a root-scoped connector's records are then matched by
        # nothing — invisible in search, with no signal that it happened.
        if state.roots_resolved:
            payload[ROOT_RECORD_GROUP_IDS_FIELD] = state.root_record_group_ids
        elif logger is not None:
            logger.warning(
                "Leaving rootRecordGroupIds untouched for %s: a group root could "
                "not be derived from the graph",
                virtual_record_id,
            )
        await write_stamped(vector_db, collections, virtual_record_id, filter_org, payload, fence)
    if logger is not None:
        # Counts at info, contents at debug: the backfill runs this for every
        # VRID in the corpus, and full arrays at info would drown the log.
        logger.debug(
            "Rewrote vector membership for virtual_record_id %s across %d "
            "collection(s) (%d connectorIds, %d recordGroupIds)",
            virtual_record_id,
            len(collections),
            len(connector_ids),
            len(record_group_ids),
        )
        logger.debug(
            "virtual_record_id %s collections=%s connectorIds=%s recordGroupIds=%s",
            virtual_record_id,
            collections,
            connector_ids,
            record_group_ids,
        )
    return list(collections)


async def _drop_points_where_no_record_remains(
    vector_db,
    locator: CollectionLocator,
    graph_provider,
    virtual_record_id: str,
    live_collections: Sequence[str],
    logger,
) -> None:
    """Remove a VRID's points from collections nothing references any more.

    Only reachable under a multi-collection strategy, and only because
    deduplication lets one VRID be indexed into several collections: the same
    file reaching PipesHub through Drive and through Slack shares a content
    identity but gets vectors in each connector type's own collection.

    When the Drive record is then deleted, the VRID still has a Slack record,
    so the rewrite branch above runs rather than the delete branch — and
    without this, the Drive collection would keep points for a record that no
    longer exists. They stay searchable, their membership stops matching the
    graph, and their metadata cites a deleted record.

    Deleting is irreversible, so a *non-empty* stale set is confirmed against a
    second graph read before acting. The re-read costs nothing in the common
    case because the set is empty — always, under ``single``, and under any
    strategy until a VRID's collections actually shrink.

    The sweep cannot tell a collection the VRID *left* from one it was never
    in, so under a multi-collection strategy it issues a filtered delete
    against each — a no-op where nothing matches. That is bounded by the number
    of managed collections (a handful in practice, ~30 at the ceiling for
    per-connector-type) and only happens on the rewrite path, so it is paid per
    departing record rather than per search. Narrowing it would need the VRID's
    previous collection set, which nothing records.
    """
    managed = set(await locator.all_collections(fresh=True))
    stale = managed - set(live_collections)
    if not stale:
        return

    # A partial read would name collections as stale that still have records.
    # Confirming costs one query on a path that is already rare.
    confirmed_state = await resolve_virtual_record_state(
        graph_provider, virtual_record_id, org_id=org_for_filter()
    )
    if not confirmed_state.complete:
        # Fail closed: an unresolved record document would drop its collection
        # out of `still_live` and leave it in `stale`, deleting points a live
        # record still needs. Keeping them is recoverable — the sweep runs
        # again on the next rewrite, and the orphan sweeper is the backstop.
        if logger is not None:
            logger.warning(
                "Skipping stale-collection cleanup for virtual record %s: the "
                "graph did not return every record document, so a collection "
                "that still holds records could look abandoned",
                virtual_record_id,
            )
        return

    still_live = set(locator.collections_for_records(confirmed_state.records))
    stale &= managed - still_live
    if not stale:
        if logger is not None:
            logger.info(
                "Virtual record %s looked stale in some collections but the "
                "re-read disagreed — keeping their points",
                virtual_record_id,
            )
        return

    filt = await vector_db.filter_collection(
        must={"orgId": org_for_filter(), "virtualRecordId": virtual_record_id}
    )
    for collection_name in sorted(stale):
        await vector_db.delete_points(collection_name=collection_name, filter=filt)
    if logger is not None:
        # Deliberately describes the *action*, not an effect it cannot observe:
        # `delete_points` reports no count, and most of these collections never
        # held the VRID at all, so the filtered delete matches nothing. Saying
        # "removed from N collections" reads as data loss on what is usually a
        # no-op. Debug rather than info because it fires per rewritten VRID —
        # one line per shared record on a large connector delete — and the
        # caller already logs the aggregate.
        logger.debug(
            "Cleared virtual_record_id %s from collection(s) it no longer "
            "belongs to: %s (a no-op in any it never had points in)",
            virtual_record_id,
            sorted(stale),
        )


async def rewrite_or_delete_virtual_record(
    vector_db,
    locator: CollectionLocator,
    graph_provider,
    virtual_record_id: str,
    logger,
    release_mapping: Callable[[list[str]], Awaitable[Any]],
) -> str:
    """Delete points if no graph records remain; otherwise rewrite both arrays.

    Returns ``"rewritten"``, ``"deleted"``, ``"kept"`` (this org's points went, but the
    mapping stays because another org still holds points) or ``"skipped"``.
    ``release_mapping`` runs after the points go and removes the virtual record's stored
    content, then its mapping row.
    """
    if not virtual_record_id or vector_db is None or locator is None:
        return "skipped"
    lock = _vrid_lock(virtual_record_id)
    async with asyncio.timeout(MEMBERSHIP_LOCK_TIMEOUT_SECONDS):
        async with lock:
            return await _rewrite_or_delete_locked(
                vector_db, locator, graph_provider, virtual_record_id, logger,
                release_mapping,
            )


# VRIDs whose mapping row was kept for another org, so the warning comes once per process, not every sweep lap.
_shared_row_kept: set[str] = set()


async def _other_orgs_hold_points(vector_db, collections: Sequence[str], virtual_record_id: str, org_id: str) -> bool:  # noqa: ANN001
    held = await vector_db.other_orgs_hold_virtual_record(virtual_record_id, org_id)
    if held is not None:
        return held
    filt = await vector_db.filter_collection(
        must={"virtualRecordId": virtual_record_id}, must_not={"orgId": org_id}
    )
    for collection_name in collections:
        page = await vector_db.scroll(
            collection_name=collection_name, scroll_filter=filt, limit=1,
            with_payload=["metadata.virtualRecordId"],
        )
        if getattr(page, "points", None):
            return True
    return False


async def _rewrite_or_delete_locked(
    vector_db,
    locator: CollectionLocator,
    graph_provider,
    virtual_record_id: str,
    logger,
    release_mapping: Callable[[list[str]], Awaitable[Any]],
) -> str:
    # Raising on both: an empty answer here deletes this virtual record's
    # points from every managed collection, and then the mapping that is the
    # only way to find orphaned points again. The re-read below guards a
    # record written concurrently; it cannot guard a graph that is down, since
    # half a second later the same call fails the same way and answers empty
    # again -- with more confidence.
    org_id = org_for_filter()
    remaining = await own_record_keys(graph_provider, virtual_record_id, org_id)

    if not remaining:
        await asyncio.sleep(EMPTY_CONFIRM_DELAY_SECONDS)
        remaining = await own_record_keys(graph_provider, virtual_record_id, org_id)
        if remaining and logger is not None:
            logger.warning(
                "Virtual record %s looked unreferenced but records %s appeared on "
                "re-read — keeping its vectors",
                virtual_record_id,
                remaining,
            )

    if remaining:
        live_collections = await _sync_vector_membership_locked(
            vector_db, locator, graph_provider, virtual_record_id, logger
        )
        if live_collections is not None:
            await _drop_points_where_no_record_remains(
                vector_db,
                locator,
                graph_provider,
                virtual_record_id,
                live_collections,
                logger,
            )
        return "rewritten"

    # No record of this org references the VRID, so nothing of this org's could still want
    # its points; another org's points (and record) are untouched by the org filter.
    # strict: a listing that failed and a deployment that genuinely holds
    # nothing both come back as [], and they want opposite outcomes. The
    # failure raises here, so its mapping row -- the orphan sweeper's only
    # handle on these points -- survives to be retried. Genuinely empty still
    # falls through and drops the mapping: there are no points to orphan, and
    # keeping it would have the sweeper find it again on every pass.
    collections = await locator.all_collections(fresh=True, strict=True)

    # Points first: the mapping is how an orphaned point set is found again, so it
    # must outlive the delete it describes. Dropping it first would strand the
    # vectors invisibly if the point delete then failed.
    filt = await vector_db.filter_collection(
        must={"orgId": org_id, "virtualRecordId": virtual_record_id}
    )
    for collection_name in collections:
        await vector_db.delete_points(collection_name=collection_name, filter=filt)
    if logger is not None:
        logger.info(
            "Deleted vector points for virtual_record_id %s from %d collection(s)",
            virtual_record_id,
            len(collections),
        )

    # One mapping row per VRID serves every org that holds it. While another org still has points on
    # it (a legacy shared VRID), the row is kept: it is the orphan sweep's only handle on them.
    if await _other_orgs_hold_points(vector_db, collections, virtual_record_id, org_id):
        if virtual_record_id not in _shared_row_kept:
            _shared_row_kept.add(virtual_record_id)
            if logger is not None:
                logger.warning(
                    "Kept the mapping of virtual record %s: another org still holds points on it", virtual_record_id,
                )
        return "kept"
    _shared_row_kept.discard(virtual_record_id)

    await release_mapping([virtual_record_id])
    return "deleted"
