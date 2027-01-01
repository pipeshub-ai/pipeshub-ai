"""A search selection below app level: what it covers and which records it admits.

A request may select record groups, folders or records beside whole apps. The
selection only narrows: what the user may read is still decided hit by hit by
``IGraphDBProvider.check_access``, which takes a scope from here to cite only a
record that lies inside the selection.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from app.config.constants.arangodb import FOLDER_MIME_TYPES, CollectionNames
from app.edition import EXTRA_REQUEST_FILTER_KEYS
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.graph_db.interface.graph_db_provider import (
    AGENT_BOUND_FILTER_KEYS,
    ALLOWED_FILTER_KEYS,
    CONNECTION_BOUND_FILTER_KEYS,
    CONTAINER_SCOPE_FILTER_KEYS,
    EXTRA_BOUND_FILTER_KEYS,
    PROJECT_BOUND_FILTER_KEYS,
    SELECTION_APPS_FILTER_KEY,
    SELECTION_FILTER_KEYS,
    STRICT_SCOPE_FILTER_KEY,
    IGraphDBProvider,
    requested_scope_ids,
)
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
)
from app.utils.user_lookup import get_caller_user

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterable, Mapping

_T = TypeVar("_T")

# Written for the reader: the Node gateway passes a 404 or 422 message through.
SELECTION_TOO_LARGE_MESSAGE = (
    "The folders and items you selected hold too many records to search at once. "
    "Select the whole drive, space or app instead, or fewer items."
)
SELECTION_NOT_READY_MESSAGE = (
    "One of the sources you selected is still being prepared for folder-level search. "
    "Select the whole app for now, or try again later."
)
# The same two, when the user selected nothing and the limit is a saved agent's.
AGENT_LIMIT_TOO_LARGE_MESSAGE = (
    "This agent is limited to folders and items that hold too many records to search "
    "at once. Ask its owner to limit it to fewer items, or to use the whole source."
)
AGENT_LIMIT_NOT_READY_MESSAGE = (
    "One of the sources this agent is limited to is still being prepared for "
    "folder-level search. Try again later."
)
SELECTION_EMPTY_MESSAGE = (
    "Nothing in your selection is available to search. The items may have been "
    "removed, or you may no longer have access to them."
)
# Written for the reader, like the messages above: Node passes it through.
CONNECTION_OUTSIDE_MESSAGE = (
    "This item is not shared with this connected app. To change what the app can "
    "see, connect it again or create a new token."
)
CONNECTION_LIMIT_TOO_LARGE_MESSAGE = (
    "This connected app is limited to folders that hold too many records to check "
    "at once. Connect it again with fewer folders, or with whole sources."
)

#: Filter keys only the server may set. A client-sent copy is dropped.
SERVER_SET_FILTER_KEYS = frozenset((*ALLOWED_FILTER_KEYS, SELECTION_APPS_FILTER_KEY))

_MEMO_SECONDS = 30.0
_MEMO_MAX_ENTRIES = 256
_memo: dict[tuple, tuple[float, SelectionScope]] = {}


def unavailable_message() -> str:
    """What a reader is told when the graph could not answer; never the store's own text."""
    from app.modules.retrieval.retrieval_service import (
        PERMISSION_CHECK_UNAVAILABLE_MESSAGE,
    )

    return PERMISSION_CHECK_UNAVAILABLE_MESSAGE


async def _answered(read: Awaitable[_T]) -> _T:
    """``read``, with a store failure raised as ``PermissionVerificationUnavailableError``.

    A failed read is "could not tell", never "outside the limit" or "nothing selected".
    The error carries a fixed reader-facing message and keeps the cause in ``__cause__``,
    so driver or store text cannot reach a tool result. Every exception is mapped,
    a programming error included: it surfaces as unavailable and is logged by the caller.
    """
    try:
        return await read
    except NotImplementedError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError(unavailable_message()) from exc


async def resolve_user_key(graph_provider: IGraphDBProvider, user_id: str, org_id: str) -> str | None:
    """The user's graph key in ``org_id`` (a person in two orgs has a node in each); None when no such user exists.
    Raises when the lookup fails."""
    user = await _answered(get_caller_user(graph_provider, user_id, raise_on_error=True, org_id=org_id))
    return (user.get("_key") or user.get("id")) if user else None


def max_selection_nodes() -> int:
    """Nested groups plus records one selection may cover. Read per call so a
    test run can lower it without a restart of every worker."""
    try:
        return max(1, int(os.getenv("SEARCH_SELECTION_MAX_NODES", "50000")))
    except (TypeError, ValueError):
        return 50_000


class SelectionTooLargeError(Exception):
    """The selection covers more nodes than ``max_selection_nodes``."""


class SelectionNotReadyError(Exception):
    """A selected source has no vector membership arrays to filter by yet."""


def selection_error(
    exc: SelectionTooLargeError | SelectionNotReadyError, *, agent_limit: bool = False,
) -> tuple[str, str]:
    """``(code, message)`` to answer a chat turn whose selection cannot be
    searched. ``agent_limit`` when the user selected nothing below app level
    and the selection is a saved agent's own limit."""
    if isinstance(exc, SelectionTooLargeError):
        return "selection_too_large", (
            AGENT_LIMIT_TOO_LARGE_MESSAGE if agent_limit else SELECTION_TOO_LARGE_MESSAGE
        )
    return "selection_not_ready", (
        AGENT_LIMIT_NOT_READY_MESSAGE if agent_limit else SELECTION_NOT_READY_MESSAGE
    )


@dataclass(frozen=True)
class VectorNarrowing:
    """What an edition adds to the vector filter (``edition_services.extra_vector_narrowing``): one condition, ``key`` is any of ``values``,
    ANDed into the filter so it can only narrow (every hit is still decided by the access check). ``values`` empty and not ``incomplete``
    means nothing can match; ``incomplete`` means the narrowing is coarser than asked (it still applies) and the answer says it may be
    short."""

    key: str = ""
    values: list[str] = field(default_factory=list)
    incomplete: bool = False
    #: Set when the values do not fit one query: the search runs once per chunk (``values`` is the first) and the results are merged. Empty: one query.
    chunks: list[list[str]] = field(default_factory=list)
    #: Set when a hit may match any of several conditions, each on its own key: the search runs once per alternative (the first is the first search), and the
    #: records they found are ranked together by one more search over their virtual records. So an alternative's key must be a field every point of a virtual
    #: record carries alike (``virtualRecordId``, or membership such as ``connectorIds``, written per virtual record). An alternative is a plain narrowing (no
    #: chunks, no alternatives of its own); its own flag and the whole narrowing's both mark the answer. Empty: one condition.
    alternatives: list[VectorNarrowing] = field(default_factory=list)


#: The vector fields an access-check row holds as the vector producer writes them (``vector_db/membership.py``): the
#: record's connector, and the record groups it belongs to directly (``groupIds``). A root group, or any other field,
#: is not on the row, so no row can be shown to satisfy it.
ROW_NARROWING_FIELDS = frozenset({CONNECTOR_IDS_FIELD, RECORD_GROUP_IDS_FIELD})


@dataclass(frozen=True)
class NarrowingScope:
    """A vector narrowing on a field of ``ROW_NARROWING_FIELDS``, as an access-check row scope: the cited copy itself
    lies in one of ``values``. Stricter than the vector condition, which holds when any copy of the virtual record does, so
    what it admits the search could also have matched. Matched as the vector field is: the row's own connector, its
    direct groups (never a group above them)."""

    key: str
    values: frozenset[str]

    def admits(self, row: Mapping[str, Any]) -> bool:
        if self.key == CONNECTOR_IDS_FIELD:
            return row.get("connectorId") in self.values
        if self.key == RECORD_GROUP_IDS_FIELD:
            return any(i in self.values for i in row.get("groupIds") or ())
        return False


@dataclass(frozen=True)
class SelectionScope:
    """What a selection covers, read from the hierarchy alone (no permissions)."""

    #: Apps and collections selected as a whole.
    app_ids: frozenset[str] = frozenset()
    #: Selected record groups and the groups nested under them, with their app.
    groups: Mapping[str, str] = field(default_factory=dict)
    #: Records under selected folders and records, as ``id -> (vrid, app id)``.
    #: A folder has no content: its vrid is empty.
    records: Mapping[str, tuple[str, str]] = field(default_factory=dict)

    @property
    def connector_ids(self) -> frozenset[str]:
        """Every app the selection touches."""
        return (
            self.app_ids
            | frozenset(self.groups.values())
            | frozenset(app for _, app in self.records.values())
        )

    @property
    def vrids(self) -> frozenset[str]:
        return frozenset(vrid for vrid, _ in self.records.values() if vrid)

    @property
    def is_empty(self) -> bool:
        """Whether the selection holds nothing a search could match."""
        return not (self.app_ids or self.groups or self.vrids)

    def admits(self, row: Mapping[str, Any]) -> bool:
        """Whether a ``check_access`` row is a node inside the selection: a
        selected app, group or record itself, or anything under one."""
        node_id = row.get("id")
        if node_id in self.records or node_id in self.groups or node_id in self.app_ids:
            return True
        if row.get("connectorId") in self.app_ids:
            return True
        return any(group_id in self.groups for group_id in row.get("groupIds") or ())

    def candidate_filter(self) -> dict[str, list[str]]:
        """The scope as a graph query narrows candidate records by it: a record
        lies inside when its app is selected whole, it is a selected record (or
        under a selected folder), or it belongs directly to a selected group.
        The same tests ``admits`` makes of an access-check row."""
        return {"apps": sorted(self.app_ids), "groups": sorted(self.groups), "records": sorted(self.records)}

    def should_clauses(self, accessible_app_ids: Iterable[str] | None = None) -> dict[str, list[str]]:
        """The vector-filter alternatives that narrow a search to the selection.

        ``accessible_app_ids`` keeps only the whole apps the caller already
        knows the user reaches; groups and records are verified per hit.
        """
        apps = self.app_ids if accessible_app_ids is None else self.app_ids & frozenset(accessible_app_ids)
        should: dict[str, list[str]] = {}
        if apps:
            should[CONNECTOR_IDS_FIELD] = sorted(apps)
        if self.groups:
            should[RECORD_GROUP_IDS_FIELD] = sorted(self.groups)
        if self.vrids:
            should["virtualRecordId"] = sorted(self.vrids)
        return should


def _ids(filters: Mapping[str, Any] | None, key: str) -> list[str]:
    values = (filters or {}).get(key)
    if not isinstance(values, (list, tuple)):
        return []
    return list(dict.fromkeys(v for v in values if isinstance(v, str) and v))


def has_selection(filters: Mapping[str, Any] | None) -> bool:
    """Whether the filters select anything below app level."""
    return any(_ids(filters, key) for key in SELECTION_FILTER_KEYS)


def limits_rows(filters: Mapping[str, Any] | None) -> bool:
    """Whether ``filters`` limit the turn to part of its apps: a selection
    below app level, or a server-set bound (present, even when empty)."""
    return has_selection(filters) or any(
        key in (filters or {}) for key in (*ALLOWED_FILTER_KEYS, *EXTRA_REQUEST_FILTER_KEYS)
    )


def row_limit_key(filters: Mapping[str, Any] | None) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """A hashable summary of what limits the turn's rows, for caching anything
    resolved from it: two turns with the same key resolve the same scopes."""
    keys = (*CONTAINER_SCOPE_FILTER_KEYS, *SELECTION_FILTER_KEYS, *ALLOWED_FILTER_KEYS, *EXTRA_REQUEST_FILTER_KEYS)
    return tuple(
        (key, tuple(sorted(_ids(filters, key)))) for key in keys if key in (filters or {})
    )


def allowed_filters(filters: Mapping[str, Any] | None) -> list[dict[str, list[str]]]:
    """Each server-set bound in ``filters`` (a saved agent's sources, a
    project's, a connected app's), as selection filters. A bound that is
    present but lists nothing admits nothing."""
    return [
        {**dict.fromkeys(("apps", "recordGroups", "records"), []), **{target: _ids(filters, key) for key, target in keys.items()}}
        for keys in (
            AGENT_BOUND_FILTER_KEYS, PROJECT_BOUND_FILTER_KEYS, CONNECTION_BOUND_FILTER_KEYS,
            EXTRA_BOUND_FILTER_KEYS,
        )
        if any(key in (filters or {}) for key in keys)
    ]


async def resolve_selection_scope(
    graph_provider: IGraphDBProvider,
    user_key: str,
    org_id: str,
    filters: Mapping[str, Any] | None,
    *,
    readable_only: bool = True,
) -> SelectionScope | None:
    """The scope ``filters`` selects, or None when they select whole apps only.

    A selected node the user cannot read is left out when ``readable_only``
    (a per-turn selection); an allow-list is taken as stored, since every hit
    is checked against the user anyway.

    Raises:
        SelectionTooLargeError: more nodes than ``max_selection_nodes``.
        PermissionVerificationUnavailableError: the graph could not answer.
    """
    group_ids, record_ids, exact_ids = (_ids(filters, key) for key in SELECTION_FILTER_KEYS)
    if not (group_ids or record_ids or exact_ids):
        return None
    app_ids = frozenset(i for key in CONTAINER_SCOPE_FILTER_KEYS for i in _ids(filters, key))

    memo_key = (org_id, user_key, readable_only, app_ids,
                frozenset(group_ids), frozenset(record_ids), frozenset(exact_ids))
    cached = _memo.get(memo_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    if readable_only:
        readable = (await _answered(graph_provider.check_access(
            user_key, org_id, node_ids=[*group_ids, *record_ids, *exact_ids],
        ))).node_ids
        group_ids = [i for i in group_ids if i in readable]
        record_ids = [i for i in record_ids if i in readable]
        exact_ids = [i for i in exact_ids if i in readable]

    limit = max_selection_nodes()
    nodes: dict[str, list[dict[str, Any]]] = {"groups": [], "records": []}
    if group_ids or record_ids or exact_ids:
        nodes = await _answered(graph_provider.get_selection_nodes(
            org_id, group_ids=group_ids, record_ids=record_ids,
            exact_record_ids=exact_ids, limit=limit,
        ))
    if nodes.get("truncated") or len(nodes["groups"]) + len(nodes["records"]) > limit:
        raise SelectionTooLargeError

    scope = SelectionScope(
        app_ids=app_ids,
        groups={g["id"]: g.get("connectorId") or "" for g in nodes["groups"] if g.get("id")},
        records={
            r["id"]: (r.get("vrid") or "", r.get("connectorId") or "")
            for r in nodes["records"]
            if r.get("id")
        },
    )
    if len(_memo) >= _MEMO_MAX_ENTRIES:
        _memo.clear()
    _memo[memo_key] = (time.monotonic() + _MEMO_SECONDS, scope)
    return scope


def selection_scopes(scopes: Iterable[Any]) -> list[SelectionScope]:
    """The scopes among ``scopes`` that are selections of places (they have apps, groups and records to read). A scope
    an edition adds through ``extra_request_scopes`` decides by ``admits`` alone: pass it on to ``check_access``, never
    read these attributes from it."""
    return [scope for scope in scopes if isinstance(scope, SelectionScope)]


def candidate_filters(scopes: Iterable[Any]) -> list[dict[str, list[str]]] | None:
    """How the selections among ``scopes`` narrow a scan of candidate records (None when none does). A scope that
    decides by ``admits`` alone narrows nothing here; the access check decides each row against it."""
    return [scope.candidate_filter() for scope in scopes if callable(getattr(scope, "candidate_filter", None))] or None


def unreached_source_ids(scopes: Iterable[Any]) -> list[str]:
    """The apps the selections among ``scopes`` reach only through some of their groups or records."""
    return [c for scope in selection_scopes(scopes) for c in sorted(scope.connector_ids - scope.app_ids)]


async def resolve_request_scopes(
    graph_provider: IGraphDBProvider,
    user_key: str,
    org_id: str,
    filters: Mapping[str, Any] | None,
) -> tuple[SelectionScope | None, list[SelectionScope]]:
    """The request's selection below app level (None without one) and every
    scope a cited record must lie in: the selection, a saved agent's sources,
    a project's sources, and any scope an edition adds (``extra_request_scopes``)."""
    from app import edition_services

    selection = await resolve_selection_scope(graph_provider, user_key, org_id, filters)
    bounds = [
        await resolve_selection_scope(graph_provider, user_key, org_id, bound, readable_only=False)
        or SelectionScope(app_ids=frozenset(bound["apps"]))
        for bound in allowed_filters(filters)
    ]
    extra = await edition_services.extra_request_scopes(graph_provider, user_key, org_id, filters)
    return selection, [*([selection] if selection is not None else []), *bounds, *extra]


def connection_sources_of(filters: Mapping[str, Any] | None) -> dict[str, list[str]] | None:
    """The connected app's limit a turn's filters carry, as the sources
    ``outside_connection`` takes; None when they carry none."""
    if not any(key in (filters or {}) for key in CONNECTION_BOUND_FILTER_KEYS):
        return None
    return {target: _ids(filters, key) for key, target in CONNECTION_BOUND_FILTER_KEYS.items()}


async def connection_bound_scope(
    graph_provider: IGraphDBProvider,
    user_key: str,
    org_id: str,
    filters: Mapping[str, Any] | None,
) -> SelectionScope | None:
    """The connected app's limit among ``filters``' bounds, or None when the
    request carries none. Resolved as ``resolve_request_scopes`` resolves it,
    so a search that already did reads it from the memo."""
    bound = {key: (filters or {})[key] for key in CONNECTION_BOUND_FILTER_KEYS if key in (filters or {})}
    if not bound:
        return None
    (selection,) = allowed_filters(bound)
    return (
        await resolve_selection_scope(graph_provider, user_key, org_id, selection, readable_only=False)
        or SelectionScope(app_ids=frozenset(selection["apps"]))
    )


def selection_app_ids(filters: Mapping[str, Any] | None) -> list[str] | None:
    """Every app a selection below app level touches, as recorded at the start
    of the turn, or None when the filters select whole apps only."""
    if not has_selection(filters):
        return None
    keys = (*CONTAINER_SCOPE_FILTER_KEYS, SELECTION_APPS_FILTER_KEY)
    return list(dict.fromkeys(i for key in keys for i in _ids(filters, key)))


async def require_membership_ready(
    graph_provider: IGraphDBProvider, scope: SelectionScope,
) -> None:
    """Raise ``SelectionNotReadyError`` when an app the selection filters by
    has no vector membership arrays: its points match no app or group term."""
    filtered_by_membership = scope.app_ids | frozenset(scope.groups.values())
    if not filtered_by_membership:
        return
    apps = await _answered(graph_provider.get_nodes_by_field_in(
        CollectionNames.APPS.value, "id", sorted(filtered_by_membership),
        return_fields=["id", "vectorMembershipBackfilled", "vectorMembershipBackfillExhausted"],
        raise_on_error=True,
    ))
    # Ids with no App document (a sentinel, an attachment id) are simply absent.
    for app in apps or []:
        if not app.get("vectorMembershipBackfilled") or app.get("vectorMembershipBackfillExhausted"):
            raise SelectionNotReadyError


def _set_bound(
    turn: dict[str, Any], keys: Mapping[str, str], sources: Mapping[str, Iterable[str]] | None,
) -> None:
    if sources is not None:
        turn.update({key: sorted(set(sources.get(target) or ())) for key, target in keys.items()})


def within_connection(
    filters: Mapping[str, Any] | None, connection_sources: Mapping[str, Iterable[str]] | None,
) -> dict[str, Any]:
    """``filters`` as a client sent them, with every server-set key dropped and
    a connected app's limit set as a bound. A request that picks nothing picks
    the whole limit, so the vector search runs inside it rather than every hit
    outside it being dropped after. The turn is always strict: a tool left with
    no app to work on must reach nothing, never every app the user can read.
    A request already strict (a project's search) that picks nothing keeps its
    empty pick: the limit only bounds it, so it reaches nothing."""
    turn = {key: value for key, value in (filters or {}).items() if key not in SERVER_SET_FILTER_KEYS}
    if connection_sources is None:
        return turn
    _set_bound(turn, CONNECTION_BOUND_FILTER_KEYS, connection_sources)
    picked = any(_ids(turn, key) for key in (*CONTAINER_SCOPE_FILTER_KEYS, *SELECTION_FILTER_KEYS))
    if not picked and not turn.get(STRICT_SCOPE_FILTER_KEY):
        turn.update({target: turn[key] for key, target in CONNECTION_BOUND_FILTER_KEYS.items()})
    turn[STRICT_SCOPE_FILTER_KEY] = True
    return turn


async def outside_connection(
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
    node_ids: Iterable[str],
    connection_sources: Mapping[str, Iterable[str]] | None,
) -> set[str]:
    """Of ``node_ids``, those a connected app limited to ``connection_sources``
    may not reach by id; none when the app has no limit.

    Raises:
        SelectionTooLargeError, PermissionVerificationUnavailableError: see
            ``resolve_selection_scope``.
    """
    ids = [i for i in dict.fromkeys(node_ids) if i]
    if connection_sources is None or not ids:
        return set()
    user_key = await resolve_user_key(graph_provider, user_id, org_id)
    if not user_key:
        return set(ids)
    bound: dict[str, Any] = {}
    _set_bound(bound, CONNECTION_BOUND_FILTER_KEYS, connection_sources)
    _, scopes = await resolve_request_scopes(graph_provider, user_key, org_id, bound)
    access = await _answered(graph_provider.check_access(user_key, org_id, node_ids=ids, scopes=scopes))
    return set(ids) - set(access.node_ids_in_scope)


async def groups_outside_connection(
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
    groups: Mapping[str, str],
    connection_sources: Mapping[str, Iterable[str]] | None,
) -> set[str]:
    """Of ``groups`` (record group id -> its app id), those a connected app limited
    to ``connection_sources`` does not cover; none when the app has no limit.

    Judged by where a group sits, not by whether the user holds a permission on
    the group node itself: a user with grants only on records inside a group
    still reaches them, so the group is inside a limit that names its app.

    Raises:
        SelectionTooLargeError, PermissionVerificationUnavailableError: see
            ``resolve_selection_scope``.
    """
    if connection_sources is None or not groups:
        return set()
    user_key = await resolve_user_key(graph_provider, user_id, org_id)
    if not user_key:
        return set(groups)
    bound: dict[str, Any] = {}
    _set_bound(bound, CONNECTION_BOUND_FILTER_KEYS, connection_sources)
    _, scopes = await resolve_request_scopes(graph_provider, user_key, org_id, bound)
    return {
        group_id for group_id, app_id in groups.items()
        if not all(scope.admits({"id": group_id, "connectorId": app_id}) for scope in scopes)
    }


async def connection_coverage(
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
    connection_sources: Mapping[str, Iterable[str]],
) -> tuple[frozenset[str], frozenset[str]]:
    """The apps and collections a connected app's limit names whole, and those
    it reaches only in part, through the folders and files it names in them.
    Both empty when the user is unknown.

    Raises:
        SelectionTooLargeError, PermissionVerificationUnavailableError: see
            ``resolve_selection_scope``.
    """
    user_key = await resolve_user_key(graph_provider, user_id, org_id)
    if not user_key:
        return frozenset(), frozenset()
    bound: dict[str, Any] = {}
    _set_bound(bound, CONNECTION_BOUND_FILTER_KEYS, connection_sources)
    _, (scope, *_) = await resolve_request_scopes(graph_provider, user_key, org_id, bound)
    return scope.app_ids, scope.connector_ids - scope.app_ids


def names_below_apps(sources: Mapping[str, Iterable[str]] | None) -> bool:
    """Whether a limit or a selection names any record group, folder or file."""
    return bool(sources) and any(sources.get(key) for key in ("recordGroups", "records"))


@dataclass(frozen=True)
class NamedNode:
    """A node a selection or a bound names, as it is stored."""

    #: The selection key that names it: ``apps``, ``kb``, ``recordGroups``,
    #: ``records`` or ``recordsExact``.
    key: str
    id: str
    doc: Mapping[str, Any]
    #: Extra fields a listing extension puts on the node's listing row (``KnowledgeHubService.named_node_items`` sets each on the row
    #: after the row is built; a key the row already has is refused). Empty for every node a selection or a limit names.
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def node_type(self) -> str:
        """``app``, ``recordGroup``, ``folder`` or ``record``, as listings name them."""
        if self.key in ("apps", "kb"):
            return "app"
        if self.key == "recordGroups":
            return "recordGroup"
        return "folder" if self.doc.get("mimeType") in FOLDER_MIME_TYPES else "record"

    @property
    def name(self) -> str:
        return self.doc.get("name") or self.doc.get("groupName") or self.doc.get("recordName") or self.id

    @property
    def in_collection(self) -> bool:
        """Whether it is a collection or lies in one. Read from the node, not
        its stored ``origin``, which is ``UPLOAD`` on a collection file."""
        if self.node_type == "app":
            return self.doc.get("type") == "KB"
        return self.doc.get("connectorName") == "KB"

    def _date(self, source: str, ingest: str) -> int | None:
        # As the knowledge hub dates a node, an app included: its own source date
        # (a collection file's is the file's own date) first, else when it was added.
        # A stored 0 is a date and stays 0, as the graph expressions read it; only a missing one falls back.
        value = self.doc.get(source)
        return value if value is not None else self.doc.get(ingest)

    @property
    def created_at(self) -> int | None:
        """When the source says it was made (for a collection file, its own
        date), else when it was synced or added."""
        return self._date("sourceCreatedAtTimestamp", "createdAtTimestamp")

    @property
    def updated_at(self) -> int | None:
        return self._date("sourceLastModifiedTimestamp", "updatedAtTimestamp")


_NAMED_COLLECTIONS = {
    "apps": CollectionNames.APPS.value,
    "kb": CollectionNames.APPS.value,
    "recordGroups": CollectionNames.RECORD_GROUPS.value,
    "records": CollectionNames.RECORDS.value,
    "recordsExact": CollectionNames.RECORDS.value,
}
_DATES = ["createdAtTimestamp", "updatedAtTimestamp", "sourceCreatedAtTimestamp", "sourceLastModifiedTimestamp"]
_NAMED_FIELDS = {
    CollectionNames.APPS.value: ["name", "type", "connectorName", *_DATES],
    CollectionNames.RECORD_GROUPS.value: [
        "groupName", "groupType", "connectorName", "connectorId", "webUrl", "hideWeburl", *_DATES,
    ],
    CollectionNames.RECORDS.value: [
        "recordName", "recordType", "mimeType", "connectorName", "connectorId", "origin", "webUrl", "hideWeburl",
        "indexingStatus", "reason", "uploadedBy", "sizeInBytes", "extension", *_DATES,
    ],
}


async def readable_named_nodes(
    graph_provider: IGraphDBProvider,
    user_key: str,
    org_id: str,
    named: Mapping[str, Iterable[str]],
    bounds: Iterable[SelectionScope],
) -> list[NamedNode]:
    """Each node ``named`` names (keyed as a selection is) that the user can
    read and that every one of ``bounds`` admits, in the order named."""
    named = {key: [i for i in ids or () if isinstance(i, str) and i] for key, ids in named.items()}
    bounds = list(bounds)
    ids = list(dict.fromkeys(i for node_ids in named.values() for i in node_ids))
    if not ids:
        return []
    access = await _answered(graph_provider.check_access(user_key, org_id, node_ids=ids, scopes=bounds))
    readable = access.node_ids_in_scope if bounds else access.node_ids
    docs: dict[str, dict[str, Mapping[str, Any]]] = {}
    for collection in dict.fromkeys(_NAMED_COLLECTIONS.values()):
        wanted = list(dict.fromkeys(
            i for key, node_ids in named.items() if _NAMED_COLLECTIONS.get(key) == collection
            for i in node_ids if i in readable
        ))
        if wanted:
            rows = await _answered(graph_provider.get_nodes_by_field_in(
                collection, "id", wanted, return_fields=["id", *_NAMED_FIELDS[collection]],
                raise_on_error=True,
            ))
            docs[collection] = {(row.get("id") or row.get("_key")): row for row in rows or []}
    return [
        NamedNode(key=key, id=node_id, doc=docs[_NAMED_COLLECTIONS[key]][node_id])
        for key, node_ids in named.items()
        for node_id in node_ids
        if node_id in docs.get(_NAMED_COLLECTIONS.get(key, ""), {})
    ]


async def connection_named_nodes(
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
    connection_sources: Mapping[str, Iterable[str]],
) -> list[NamedNode]:
    """The top-level items a connected app's limit lets it open: each app,
    collection, record group, folder and file the limit names that the user
    can read. Empty when the user is unknown.

    Raises:
        SelectionTooLargeError, PermissionVerificationUnavailableError: see
            ``resolve_selection_scope``.
    """
    user_key = await resolve_user_key(graph_provider, user_id, org_id)
    if not user_key:
        return []
    bound: dict[str, Any] = {}
    _set_bound(bound, CONNECTION_BOUND_FILTER_KEYS, connection_sources)
    _, bounds = await resolve_request_scopes(graph_provider, user_key, org_id, bound)
    named = {key: connection_sources.get(key) or () for key in ("apps", "recordGroups", "records")}
    return await readable_named_nodes(graph_provider, user_key, org_id, named, bounds)


async def prepare_turn_scope(
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
    filters: Mapping[str, Any] | None,
    *,
    agent_sources: Mapping[str, Iterable[str]] | None = None,
    project_sources: Mapping[str, Iterable[str]] | None = None,
    connection_sources: Mapping[str, Iterable[str]] | None = None,
    require_vector_ready: bool = True,
) -> dict[str, Any]:
    """A chat turn's filters with the server-set keys in place.

    Client-sent copies of the server-set keys are always dropped, and
    ``agent_sources`` (``apps`` / ``recordGroups`` / ``records``, as stored on
    a saved agent) always bound what the turn may cite or read by id. Without
    a selection below app level nothing else changes. With one, the selection
    is resolved once so that a selection that cannot be searched fails the
    turn before the model runs, the apps it touches are recorded for the tools
    that work per app, and ``project_sources`` (same shape, a project's) bound
    it too. ``connection_sources`` (same shape, what the user let the connected
    app making the request see) always bounds the turn; see ``within_connection``.

    Raises:
        SelectionTooLargeError, SelectionNotReadyError: see ``resolve_selection_scope``
            and ``require_membership_ready``.
        PermissionVerificationUnavailableError: the graph could not answer.
    """
    turn = within_connection(filters, connection_sources)

    def bind(keys: Mapping[str, str], sources: Mapping[str, Iterable[str]] | None) -> None:
        if sources is not None:
            turn.update({key: sorted(set(sources.get(target) or ())) for key, target in keys.items()})

    # Without a selection a whole-source agent still bounds the tools that
    # read a record by id, which no search filter narrows.
    bind(AGENT_BOUND_FILTER_KEYS, agent_sources)
    if not has_selection(turn):
        named = frozenset(i for key in CONTAINER_SCOPE_FILTER_KEYS for i in _ids(turn, key))
        if connection_sources is not None and names_below_apps(connection_sources) and named:
            # Whole apps named under a limit of folders or files: record those the limit
            # reaches, as a selection would, for the tools that work per app.
            user_key = await resolve_user_key(graph_provider, user_id, org_id)
            limit = await connection_bound_scope(graph_provider, user_key, org_id, turn) if user_key else None
            turn[SELECTION_APPS_FILTER_KEY] = sorted(named & limit.connector_ids) if limit is not None else []
        return turn
    # The selection is the whole scope of the turn: where it leaves a tool
    # with no app to work on, that means nothing, never everything.
    turn[STRICT_SCOPE_FILTER_KEY] = True
    bind(PROJECT_BOUND_FILTER_KEYS, project_sources)
    user_key = await resolve_user_key(graph_provider, user_id, org_id)
    scope = (await resolve_request_scopes(graph_provider, user_key, org_id, turn))[0] if user_key else None
    if scope is not None and not scope.is_empty:
        if require_vector_ready:
            await require_membership_ready(graph_provider, scope)
        touched = scope.connector_ids - scope.app_ids
        if connection_sources is not None:
            # Only the apps the limit reaches: a folder the request names in
            # another app must not send a scan there.
            limit = await connection_bound_scope(graph_provider, user_key, org_id, turn)
            reach = limit.connector_ids if limit is not None else frozenset()
            touched &= reach
            if names_below_apps(connection_sources):
                # Tools that work per app scan only the recorded apps under such a
                # limit, so whole apps the request names are recorded too, inside it.
                touched |= reach & frozenset(i for key in CONTAINER_SCOPE_FILTER_KEYS for i in _ids(turn, key))
        turn[SELECTION_APPS_FILTER_KEY] = sorted(touched)
    return turn


async def unreadable_scope_error(
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
    filters: Mapping[str, Any] | None,
) -> tuple[str, str] | None:
    """``(code, message)`` when the user can read nothing the turn's filters
    admit, so a turn that can only search answers at once rather than
    searching in vain until its time runs out. None when something may be
    readable, or when that cannot be told cheaply: the search then says so.
    Distinct from a search that finds no hits.
    """
    if has_selection(filters):
        user_key = await resolve_user_key(graph_provider, user_id, org_id)
        if not user_key:
            return None
        # Memoized: prepare_turn_scope resolved the same selection a moment ago.
        selection = await resolve_selection_scope(graph_provider, user_key, org_id, filters)
        if selection is not None and selection.is_empty:
            return "selection_empty", SELECTION_EMPTY_MESSAGE
        return None
    from app.harness.knowledge.service import KnowledgePublications
    from app.modules.retrieval.retrieval_service import (
        ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE,
    )

    # Only the containers: every other filter narrows further, so nothing in
    # the wider scope means nothing in the turn's.
    containers = await graph_provider.get_accessible_containers(
        user_id, org_id, {key: (filters or {})[key] for key in CONTAINER_SCOPE_FILTER_KEYS if key in (filters or {})},
    )
    if containers.fallback_reason is None and containers.is_empty:
        # What is published to the user is searched too, though they hold no role on it: a source the turn names, else
        # any collection the assistant would offer. A strict turn that names none reaches none.
        publications = KnowledgePublications(graph_provider, getattr(graph_provider, "config_service", None))
        if requested_scope_ids(filters) is not None:
            reached = bool(await publications.containers_for(user_id, org_id, filters))
        else:
            strict = (filters or {}).get(STRICT_SCOPE_FILTER_KEY)
            reached = not strict and bool(await publications.collections_for(user_id, org_id))
        if reached:
            return None
        return "accessible_records_not_found", ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE
    return None
