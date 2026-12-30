"""Knowledge Hub Unified Browse Service"""

import asyncio
import contextlib
import inspect
import logging
import math
import re
import time
import traceback
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any, TypeVar

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    CollectionNames,
    ProgressStatus,
)
from app.config.constants.service import config_node_constants
from app.connectors.sources.localKB.api.knowledge_hub_models import (
    AppliedFilters,
    AvailableFilters,
    BreadcrumbItem,
    CountItem,
    CountsInfo,
    CurrentNode,
    FilterOption,
    FiltersInfo,
    ItemPermission,
    KnowledgeHubNodesResponse,
    NodeItem,
    NodeType,
    OriginType,
    PaginationInfo,
    ParentRef,
    PermissionsInfo,
    PersonRef,
    SortField,
    SortOrder,
)
from app.connectors.sources.localKB.handlers.kh_listing_ext import (
    EXT_CURSOR_MAX_AGE,
    NO_LISTING,
    KnowledgeHubListing,
    RootGate,
)
from app.connectors.sources.localKB.handlers.kh_search import (
    SearchPage,
    at_least_shown,
    exact_turn,
    search_page,
)
from app.core.org_context import for_org
from app.exceptions.graph_db_exceptions import (
    KnowledgeHubListingBusy,
    KnowledgeHubListingNotReady,
    KnowledgeHubListingTooLarge,
    is_out_of_memory,
    listing_busy,
)
from app.models.entities import (
    RecordType,
    answered_link,
    learn_app_types,
    substitute_user_email,
)
from app.modules.demo_data.access import excluded_demo_connector_ids
from app.modules.retrieval.result_provenance import people_view, read_people
from app.modules.retrieval.selection_scope import NamedNode
from app.services.graph_db.interface.graph_db_provider import (
    KH_SKIP_READS,
    IGraphDBProvider,
)
from app.utils import error_class
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.kh_cursor import (
    Boundary,
    CursorError,
    KnowledgeHubCursor,
    decode,
    derive_cursor_secret,
    encode,
)
from app.utils.request_deadline import seconds_left
from app.utils.user_lookup import get_caller_user
from app.utils.user_messages import DATABASE_UNREACHABLE, action_failed

_T = TypeVar("_T")
HTTP_SERVER_ERROR = 500


#: What a cursor of an active listing may carry in ``filters``: the listing's own keys and its ``ext``. Nothing else, so a
#: scope built for the request cannot reach a cursor.
_ACTIVE_CURSOR_FILTER_KEYS = frozenset({
    "search_query", "node_types", "record_types", "indexing_status", "created_at", "updated_at", "size", "origins",
    "connector_ids", "author_ids", "modifier_ids", "record_group_ids", "only_containers", "ext",
})
_DIFFERENT_LISTING = "Invalid cursor: issued for a different listing"


def _cursor_safe(filters: dict[str, Any]) -> None:
    """Raises when ``filters`` holds a key an active listing's cursor may not carry."""
    if "ext" in filters and not set(filters) <= _ACTIVE_CURSOR_FILTER_KEYS:
        raise RuntimeError("a cursor filter outside the listing's keys")


def _for_provider(filters: dict[str, Any]) -> dict[str, Any]:
    """A listing's filters as a provider is given them: ``ext`` stays in the cursor and reaches no provider."""
    return {k: v for k, v in filters.items() if k != "ext"}


def _reconcile_ext(*, url_ext: str | None, outer_ext: str | None, cursor: Any, active: bool) -> str | None:  # noqa: ANN401
    """The one ``ext`` of a request, from the request's own, a bounded cursor's and the signed cursor's.

    Raises ``BrowseRequestError`` (400, the existing text, no value echoed) when two of them differ, when a cursor carries
    an ``ext`` that this request's listing is not active for, or when an ``ext`` is given to an inactive listing."""
    cursor_ext = (cursor.filters or {}).get("ext") if cursor is not None else None
    given = [value for value in (url_ext, outer_ext, cursor_ext) if value is not None]
    if not active:
        if given:
            raise BrowseRequestError(_DIFFERENT_LISTING, 400)
        return None
    if len(set(given)) > 1:
        raise BrowseRequestError(_DIFFERENT_LISTING, 400)
    if cursor is not None and given and cursor_ext is None:
        # A cursor issued without the extension, resumed under it.
        raise BrowseRequestError(_DIFFERENT_LISTING, 400)
    return given[0] if given else None


SCAN_BUDGET_S = 1.0     # how long one request keeps going on from an empty page whose scan stopped at a bound


class BrowseRequestError(Exception):
    """A browse request this service can explain to the person who made it.

    Only messages written here for a reader travel in one of these. Everything
    else that goes wrong — including a ``ValueError`` the graph client raises for
    its own reasons, such as a transaction it can no longer find — is internal,
    and the caller answers it with a generic message instead.
    """

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# A page number re-traverses: every page walked is one listing query, however
# few rows it holds, so the bound counts pages. Cursors have no such cost.
MAX_PAGE_WALK = 50

# Filter options list the user's sources, and a tenant with more Apps and
# collections than this has a filter dropdown nobody can use anyway.
_MAX_FILTER_SOURCES = 500

_START_TYPES = {
    "app": "app", "kb": "app", "recordGroup": "recordGroup",
    "folder": "record", "record": "record",
}


_MAX_SAFE_INTEGER = 2**53 - 1


def _embed_progress(doc: dict[str, Any]) -> dict[str, int | None]:
    """The embedding progress of a record row, or none.

    Only an ``IN_PROGRESS`` record has any: the indexer does not clear the
    counts when a record is queued, paused or switched to manual indexing, so
    they can be stale. Both counts are plain numbers read back as stored, so a
    missing, negative, non-finite, boolean or beyond-JSON-safe pair is dropped
    rather than shown, and a count that ran ahead of the total is held at it.
    """
    none: dict[str, int | None] = {"embedDone": None, "embedTotal": None}
    if doc.get("indexingStatus") != "IN_PROGRESS":
        return none
    done, total = doc.get("embedDone"), doc.get("embedTotal")
    for value in (done, total):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return none
    if total < 1 or done < 0 or total > _MAX_SAFE_INTEGER or done > _MAX_SAFE_INTEGER:
        return none
    return {"embedDone": min(int(done), int(total)), "embedTotal": int(total)}


def _start_type(parent_type: str | None) -> str:
    """The kind of node a scoped listing starts from, for the type in the URL."""
    return _START_TYPES.get(parent_type or "", "record")


def _listing_mode(parent_id: str | None, flatten: bool) -> str:
    if parent_id is None:
        return "search" if flatten else "root"
    return "flatten" if flatten else "browse"


_SORT_FROM_PROVIDER = {
    "name": "name",
    "createdAt": "createdAt",
    "updatedAt": "updatedAt",
    "sizeInBytes": "size",
    "nodeType": "type",
    "origin": "origin",
}


def _flatten_for_cursor(mode: str | None, *, request_flatten: bool) -> bool:
    """The cursor already chose this listing. A later request must not retarget it."""
    if mode in ("search", "flatten"):
        return True
    if mode in ("root", "browse"):
        return False
    return request_flatten


def _without_apps(access: dict[str, Any], app_ids: frozenset[str]) -> dict[str, Any]:
    """The access context with these Apps out of the gate and their grants dropped."""
    if not app_ids:
        return access
    out = {**access, "gated_app_ids": [a for a in access.get("gated_app_ids") or [] if a not in app_ids]}
    if access.get("by_connector") is not None:
        out["by_connector"] = {k: v for k, v in access["by_connector"].items() if k not in app_ids}
    return out


def _only_apps(access: dict[str, Any], app_ids: frozenset[str]) -> dict[str, Any]:
    """The access context with only these Apps left in the gate."""
    out = {**access, "gated_app_ids": [a for a in access.get("gated_app_ids") or [] if a in app_ids]}
    if access.get("by_connector") is not None:
        out["by_connector"] = {k: v for k, v in access["by_connector"].items() if k in app_ids}
    return out


WARM_RECORD_OPEN_TIMEOUT_SECONDS = 60


class KnowledgeHubService:
    """Service for unified Knowledge Hub browse API"""

    # The API's sort names to the provider's, one map for every listing mode.
    _SORT_FIELDS = {
        "name": "name",
        "createdAt": "createdAt",
        "updatedAt": "updatedAt",
        "size": "sizeInBytes",
        "type": "nodeType",
        "origin": "origin",
    }

    def __init__(
        self,
        logger: logging.Logger,
        graph_provider: IGraphDBProvider,
        config_service: ConfigurationService | None = None,
        excluded_app_ids: frozenset[str] | None = None,
    ) -> None:
        self.logger = logger
        self.graph_provider = graph_provider
        self.config_service = config_service
        self._cursor_secret: bytes | None = None
        # The Acme Corp demo, for someone who switched it off. Callers that
        # already know it pass `excluded_app_ids`; otherwise it is read per
        # request from `config_service`.
        self._excluded_app_ids = excluded_app_ids

    async def _excluded_apps(self, user_id: str, org_id: str) -> frozenset[str]:
        if self._excluded_app_ids is not None:
            return self._excluded_app_ids
        if self.config_service is None:
            return frozenset()
        try:
            return await excluded_demo_connector_ids(
                self.graph_provider, self.config_service, org_id, user_id
            )
        except Exception as exc:
            self.logger.warning("demo data setting unreadable for user=%s: %s", user_id, exc)
            return frozenset()

    async def _get_cursor_secret(self) -> bytes | None:
        """The cursor-signing key, derived once, or None when nothing can sign.

        An unsigned cursor is an editable one, and what a cursor carries decides
        what the next page looks at, so a caller with no config service (the
        agent tools, which page by number) gets pages **without** cursors rather
        than unsigned ones, and any cursor it is handed is refused.
        """
        if self._cursor_secret is None:
            if self.config_service is None:
                return None
            # Cached, as the auth middleware reads it: this service is built per request, so its own copy never outlives one.
            secret_keys = await self.config_service.get_config(
                config_node_constants.SECRET_KEYS.value, use_cache=True
            )
            self._cursor_secret = derive_cursor_secret(
                (secret_keys or {}).get("scopedJwtSecret")
            )
        return self._cursor_secret

    async def cursor_ext(self, cursor: str | None, user_id: str, org_id: str) -> str | None:
        """The ``ext`` a presented cursor carries, or None: no cursor, one that does not verify (the listing refuses it
        itself, with its own answer), or one that carries none."""
        if not cursor:
            return None
        try:
            secret = await self._get_cursor_secret()
            if secret is None:
                return None
            issued = decode(cursor, secret, expected_user_id=user_id, expected_org_id=org_id)
        except CursorError:
            return None
        value = (issued.filters or {}).get("ext")
        return value if isinstance(value, str) else None

    async def cursor_origins(self, cursor: str | None, user_id: str, org_id: str) -> list[str] | None:
        """The origins filter a presented cursor of this service carries, ``[]`` when it carries none (it lists every
        origin), or None: no cursor, or one that does not verify (the listing refuses it itself, with its own answer)."""
        if not cursor:
            return None
        try:
            secret = await self._get_cursor_secret()
            if secret is None:
                return None
            issued = decode(cursor, secret, expected_user_id=user_id, expected_org_id=org_id)
        except CursorError:
            return None
        value = (issued.filters or {}).get("origins")
        return [o for o in value if isinstance(o, str)] if isinstance(value, list) else []

    async def renewed_cursor(self, cursor: str, user_id: str, org_id: str) -> str:
        """``cursor`` stamped as issued now, nothing else changed: the same boundary, filters (and ``ext``), parent, user, org
        and limit, signed again. A listing that keeps a cursor of this service on one of its own hands out the renewed one, so
        each hop that comes within the age limit of the last answer keeps the whole walk alive, while a cursor that was
        already older than the limit, or that does not verify for this user and org, is refused here.

        Raises:
            BrowseRequestError: 400, the cursor does not verify or is older than the limit of one that carries an ``ext``.
        """
        secret = await self._get_cursor_secret()
        if secret is None:
            raise BrowseRequestError("Invalid cursor: cursor paging is not configured", 400)
        try:
            issued = decode(cursor, secret, expected_user_id=user_id, expected_org_id=org_id)
            if (issued.filters or {}).get("ext") is not None:
                decode(cursor, secret, expected_user_id=user_id, expected_org_id=org_id, max_age_seconds=EXT_CURSOR_MAX_AGE)
        except CursorError as exc:
            raise BrowseRequestError(f"Invalid cursor: {exc}", 400) from exc
        return encode(replace(issued, issued_at_ms=int(time.time() * 1000)), secret)

    def _sort_field(self, sort_by: str) -> str:
        return self._SORT_FIELDS.get(sort_by, "name")

    async def _applied_filters(
        self,
        cursor: str | None,
        user_id: str,
        org_id: str,
        *,
        q: str | None,
        node_types: list[str] | None,
        record_types: list[str] | None,
        origins: list[str] | None,
        connector_ids: list[str] | None,
        indexing_status: list[str] | None,
        created_at: dict | None,
        updated_at: dict | None,
        size: dict | None,
        sort_by: str,
        sort_order: str,
        author_ids: list[str] | None = None,
        modifier_ids: list[str] | None = None,
    ) -> AppliedFilters:
        """The filters this page actually used. A cursor's, when one was sent."""
        if cursor:
            secret = await self._get_cursor_secret()
            if secret is not None:
                issued = decode(cursor, secret, expected_user_id=user_id, expected_org_id=org_id)
                stored = issued.filters or {}
                return AppliedFilters(
                    q=stored.get("search_query"),
                    nodeTypes=stored.get("node_types"),
                    recordTypes=stored.get("record_types"),
                    origins=stored.get("origins"),
                    connectorIds=stored.get("connector_ids"),
                    authorIds=stored.get("author_ids"),
                    modifierIds=stored.get("modifier_ids"),
                    indexingStatus=stored.get("indexing_status"),
                    createdAt=stored.get("created_at"),
                    updatedAt=stored.get("updated_at"),
                    size=stored.get("size"),
                    sortBy=_SORT_FROM_PROVIDER.get(issued.sort_by or "", sort_by),
                    sortOrder=(issued.sort_order or sort_order).lower(),
                )
        return AppliedFilters(
            q=q,
            nodeTypes=node_types,
            recordTypes=record_types,
            origins=origins,
            connectorIds=connector_ids,
            authorIds=author_ids,
            modifierIds=modifier_ids,
            indexingStatus=indexing_status,
            createdAt=created_at,
            updatedAt=updated_at,
            size=size,
            sortBy=sort_by,
            sortOrder=sort_order,
        )

    def _decode_cursor(
        self,
        token: str | None,
        secret: bytes | None,
        user_id: str,
        org_id: str,
        *,
        mode: str,
        parent_id: str | None = None,
        parent_type: str | None = None,
    ) -> KnowledgeHubCursor | None:
        """A cursor that does not verify, or was issued by another listing, is a
        400, never a silent first page.

        A caller's cursor is refused up front when nothing can verify it, so a
        token reaching here unsigned is one this service made to walk to a page
        number and never handed out.
        """
        if not token:
            return None
        try:
            cursor = decode(token, secret, expected_user_id=user_id, expected_org_id=org_id)
        except CursorError as exc:
            raise BrowseRequestError(f"Invalid cursor: {exc}", 400) from exc
        # A cursor that names no mode fails here too: it cannot say where it is from.
        issued_for = (cursor.mode, cursor.parent_id, _start_type(cursor.parent_type))
        if issued_for != (mode, parent_id, _start_type(parent_type)):
            raise BrowseRequestError("Invalid cursor: issued for a different location", 400)
        return cursor.with_fresh_counts()

    async def _walk_pages(
        self,
        fetch_page: Callable[..., Awaitable[SearchPage]],
        cursor_token: str | None,
        page: int,
        limit: int,
        *,
        browse: bool = False,
        placing: bool = False,
    ) -> SearchPage:
        """One page, by cursor if given, otherwise by reading the rows before `page` and then the page from where they end.

        ``fetch_page(token, rows)`` reads ``rows`` rows past the cursor ``token`` (None: from the start); ``browse``: one level below a start. ``placing``:
        ``fetch_page`` also takes ``skip``, the rows to pass over before its page in the same read (``kh_search.search_page``)."""
        async def fetch(token: str | None, rows: int = limit) -> SearchPage:
            # A provider that stopped looking at a bound before it had a page leaves a page with no rows and a cursor to go on with: go on, within a time budget,
            # so that in practice a caller sees rows or the end. Only if the budget runs out is the empty page returned (with its cursor).
            started = time.monotonic()
            got = await fetch_page(token, rows)
            while not got.rows and got.scan_cursor and time.monotonic() - started < SCAN_BUDGET_S:
                got = await fetch_page(got.scan_cursor, rows)
            return got
        if cursor_token:
            return await fetch(cursor_token)
        if page > MAX_PAGE_WALK:
            raise BrowseRequestError(
                f"Invalid page: page must not exceed {MAX_PAGE_WALK}. "
                f"Use the cursor from a previous response.",
                400,
            )
        # The rows before the page are read as many at a time as the backend takes (``kh_skip_rows``; a page's worth unless it says more): on a backend whose every
        # read pays the listing's fixed cost (per connector: its state, its access classes), page N is then about two reads, not N. A read that stopped early at a
        # bound is continued from where it stopped until every row before the page is read; one that found no row within the scan budget is handed back as it is
        # (no rows, its cursor), never a page from too early.
        step = getattr(self.graph_provider, "kh_browse_skip_rows" if browse else "kh_skip_rows", 0)
        step = step if type(step) is int and step > limit else limit      # exactly an int: a spec'd test double passes isinstance
        # A backend that takes large reads and a fetch that can pass over rows: the last up to ``step`` rows before the page are read with the page, in one read
        # (the page then pays the listing's fixed cost once, not once for the rows before it and again for itself).
        place = placing and step > limit
        token, left = None, (page - 1) * limit
        skipping = KH_SKIP_READS.set({"page_rows": limit})
        try:
            while left > (step if place else 0):
                got = await fetch(token, min(left, step))
                if not got.next_cursor:
                    return replace(got, rows=[], start_index=0, end_index=0, next_cursor=None, prev_cursor=None)
                if not got.rows:
                    return got
                left -= len(got.rows)
                token = got.next_cursor
        finally:
            KH_SKIP_READS.reset(skipping)
        started = time.monotonic()
        while left:
            got = await fetch_page(token, limit, skip=left)
            if got.skipped == left and (got.scan_cursor or 0 < len(got.rows) < limit and got.next_cursor):
                # placed, and the scan stopped at a bound inside the page: the page is read alone from where it starts, with a scan of its own, as after a read of the rows before it
                return await fetch(got.placed_cursor)
            if got.rows:
                return got
            if not got.next_cursor:
                return replace(got, rows=[], start_index=0, end_index=0, next_cursor=None, prev_cursor=None)
            if got.skipped == left or (not got.skipped and time.monotonic() - started >= SCAN_BUDGET_S):
                return got
            # the scan stopped at a bound before every row before the page was passed: the rest are passed from where it got to
            left -= got.skipped
            token = got.next_cursor
        return await fetch(token)

    def _page_from_partition(
        self,
        part: dict[str, Any],
        cursor: KnowledgeHubCursor | None,
        secret: bytes,
        *,
        filters: dict[str, Any],
        sort_field: str,
        sort_dir: str,
        parent_id: str | None,
        parent_type: str | None,
        mode: str,
        user_id: str,
        org_id: str,
        want_counts: bool,
        limit_apps: list[str] | None = None,
    ) -> SearchPage:
        """A single-partition listing (root or scoped) as a page, with its cursors.

        Browse and a scoped flatten are one query, so there is nothing to merge
        — but the page shape, the boundary and the carried total are the same
        as a global search's, which is what lets one response builder serve both.
        """
        rows = part["rows"]
        direction = cursor.direction if cursor else "next"

        if cursor is not None and cursor.total is not None:
            total, counts, total_capped, counted_at = cursor.total, cursor.counts_by_type, cursor.total_capped, cursor.counted_at_ms
        else:
            counted_at = int(time.time() * 1000)
            total_capped = bool(part.get("totalCapped"))
            total = part["total"] if part["total"] is not None else len(rows)
            if want_counts and part.get("counts") is not None:
                counts = part["counts"]
            elif want_counts:
                counts = dict(Counter(entry["nodeType"] for entry in part["ids"]))
            else:
                counts = None

        seen_before = 0
        if cursor is not None:
            seen_before = (
                cursor.items_seen if direction == "next"
                else max(0, cursor.items_seen - len(rows))
            )
        # Going back, `hasMore` means more rows lie *before* this page; the page
        # ahead is the one the caller just came from and always exists.
        has_next = part["hasMore"] if direction == "next" else True
        has_prev = (cursor is not None) if direction == "next" else part["hasMore"]
        total, total_capped = at_least_shown(total, seen_before + len(rows), capped=total_capped)

        _cursor_safe(filters)

        def issue(row: dict[str, Any], next_direction: str, items_seen: int) -> str:
            return encode(
                KnowledgeHubCursor(
                    boundary=Boundary.of(row),
                    direction=next_direction,
                    items_seen=items_seen,
                    total=total,
                    total_capped=total_capped,
                    counts_by_type=counts,
                    filters=filters,
                    sort_by=sort_field,
                    sort_order=sort_dir,
                    parent_id=parent_id,
                    parent_type=parent_type,
                    via_parent_id=cursor.via_parent_id if cursor else None,
                    mode=mode,
                    user_id=user_id,
                    org_id=org_id,
                    limit_apps=limit_apps,
                    counted_at_ms=counted_at,
                ),
                secret,
            )

        # A scan that stopped at a bound before it had a page says where it got to: the page may have no rows and still has somewhere to go, both ways
        # (every row between the cursor and ``resume`` was looked at and is not listed, so the way back starts at ``resume`` too).
        resume = part.get("resume")
        next_edge = (rows[-1] if rows else resume) if direction == "prev" else (resume or (rows[-1] if rows else None))
        prev_edge = (resume or (rows[0] if rows else None)) if direction == "prev" else (rows[0] if rows else resume)
        next_cursor = issue(next_edge, "next", seen_before + len(rows)) if next_edge and has_next else None
        prev_cursor = issue(prev_edge, "prev", seen_before) if prev_edge and has_prev else None
        return SearchPage(
            rows=rows,
            total=total,
            counts_by_type=counts,
            start_index=seen_before + 1 if rows else 0,
            end_index=seen_before + len(rows),
            next_cursor=next_cursor,
            prev_cursor=prev_cursor,
            total_capped=total_capped,
            scan_cursor=(next_cursor if direction == "next" else prev_cursor) if not rows and resume else None,
            cursor_after=lambda count: issue(rows[count - 1], "next", seen_before + count),
        )

    async def root_gate(
        self, *, user_key: str, org_id: str, excluded: frozenset[str], parent_id: str | None,
        within_app_ids: Iterable[str] | None, connector_ids: list[str] | None,
    ) -> RootGate:
        """Who the user is for a listing, resolved once: the user's access context less the ``excluded`` Apps, narrowed to
        ``within_app_ids`` (a connection's limit, root only) and, at the root, less the Apps no top-level listing shows. The
        listing queries, the global search and the filter options all gate on this one answer."""
        access = _without_apps(
            await self._shared(
                ("gate", user_key, org_id),
                lambda: self.graph_provider.get_knowledge_hub_access_context_v2(user_key=user_key, org_id=org_id),
            ),
            excluded,
        )
        within: frozenset[str] | None = None
        limit_apps: list[str] | None = None
        narrowed: list[str] | None = None
        if parent_id is None and within_app_ids is not None:
            # Read once: it may be a one-shot iterable.
            limit_set = frozenset(within_app_ids)
            limit_apps = sorted(limit_set)
            within = limit_set
            if connector_ids:
                within &= frozenset(connector_ids)
            narrowed = sorted(within)
            access = _only_apps(access, within)
        if parent_id is None:
            # A project's own file collection is opened from its project, by id;
            # the top-level listing, global search and filter options leave it out.
            hidden = frozenset(await self.graph_provider.get_hidden_app_ids(access["gated_app_ids"]))
            access = _without_apps(access, hidden)
            excluded = excluded | hidden
        return RootGate(
            user_key=user_key, access=access, excluded=excluded, within=within, limit_apps=limit_apps, narrowed=narrowed,
        )

    async def flatten_gate(self, gate: RootGate, *, org_id: str) -> RootGate:
        """``gate`` as a root search needs it: a provider that cannot read the grants inside each page (or whose copy of them is
        not current) is given them, read fresh once for all (``v3``), less the Apps the first read left out."""
        if gate.v3:
            return gate          # already read fresh for all: nothing to read again
        access, excluded, within, user_key = gate.access, gate.excluded, gate.within, gate.user_key
        if getattr(self.graph_provider, "kh_grants_per_connector", False) is not True \
                or not await self.graph_provider.kh_pages_read_grants(user_key, org_id, sorted(access["gated_app_ids"])):
            fresh = await self.graph_provider.get_knowledge_hub_access_v3(user_key=user_key, org_id=org_id)
            # An App the viewer was gated into after the first read was never asked whether it is hidden (a project's own
            # file collection): ask it now, as the first read's were, rather than list it
            gained = sorted(set(fresh.get("gated_app_ids") or ()) - set(access.get("gated_app_ids") or ()) - excluded)
            hidden_now = frozenset(await self.graph_provider.get_hidden_app_ids(gained)) if gained else frozenset()
            access = _without_apps(fresh, excluded | hidden_now)
            if within is not None:
                access = _only_apps(access, within)
            return replace(gate, access=access, v3=True)
        return gate

    async def named_gate(
        self, user_id: str, org_id: str, *, within_app_ids: Iterable[str] | None, connector_ids: list[str] | None,
    ) -> RootGate | None:
        """The root gate of a root search for ``user_id`` (None when the viewer is unknown), settled as ``get_nodes`` settles it:
        the same reads in the same order, ``root_gate`` and then ``flatten_gate``."""
        user = await self._viewer(user_id, org_id)
        if not user:
            return None
        excluded = await self._in_time(self._excluded_apps(user_id, org_id))
        gate = await self.root_gate(
            user_key=user.get("_key"), org_id=org_id, excluded=excluded, parent_id=None,
            within_app_ids=within_app_ids, connector_ids=connector_ids,
        )
        return await self.flatten_gate(gate, org_id=org_id)

    async def _v2_nodes(
        self,
        *,
        user_id: str,
        user_key: str,
        org_id: str,
        parent_id: str | None,
        parent_type: str | None,
        limit: int,
        page: int,
        cursor: str | None,
        sort_by: str,
        sort_order: str,
        filters: dict[str, Any],
        flatten: bool,
        want_counts: bool,
        exact_total: bool = False,
        max_depth: int = 50,
        access: dict[str, list[str]],
        excluded: frozenset[str] = frozenset(),
        within: frozenset[str] | None = None,
        fresh: bool = False,
        limit_apps: list[str] | None = None,
        listing: KnowledgeHubListing = NO_LISTING,
        ext: str | None = None,
        outer_ext: str | None = None,
    ) -> tuple[SearchPage, dict[str, Any] | None]:
        """One page of a listing or search, plus the `scope` a scoped request carries.

        Three modes, one shape: a global search is partitioned and merged, while
        a root listing and a scoped browse or flatten are each a single query
        that also returns `currentNode`, `parentNode` and the breadcrumb trail.
        `exact_total` (a provider with `kh_exact_totals`): the total is counted
        whole, and again when the cursor carries it as a lower bound.
        """
        secret = await self._get_cursor_secret()
        # Nothing can verify it, so it cannot be trusted to say where to resume.
        if cursor and secret is None:
            raise BrowseRequestError("Invalid cursor: cursor paging is not configured", 400)
        # Mode, parent, sort and filters travel in the cursor. The request's
        # search text must not turn a search page into a browse, or the reverse.
        if cursor:
            try:
                issued = decode(cursor, secret, expected_user_id=user_id, expected_org_id=org_id)
            except CursorError as exc:
                raise BrowseRequestError(f"Invalid cursor: {exc}", 400) from exc
            # A cursor carries the total it was first counted with. One issued
            # to a listing that was not narrowed to the same Apps would report
            # rows outside them in that total.
            issued_filters = issued.filters or {}
            issued_apps = issued_filters.get("connector_ids") or ()
            if within is not None and (not issued_apps or not set(issued_apps) <= within):
                raise BrowseRequestError("Invalid cursor: issued for a different listing", 400)
            # The Apps it may page over can be a filter's subset of the limit,
            # so the limit itself is compared: a smaller limit's cursor would
            # resume, and report its total, over a larger one.
            if issued.limit_apps != limit_apps:
                raise BrowseRequestError("Invalid cursor: issued for a different listing", 400)
            flatten = _flatten_for_cursor(issued.mode, request_flatten=flatten)
            if issued_filters.get("ext") is not None:
                try:
                    # A cursor of an extended listing is short-lived: its scope is read again on every page.
                    decode(cursor, secret, expected_user_id=user_id, expected_org_id=org_id, max_age_seconds=EXT_CURSOR_MAX_AGE)
                except CursorError as exc:
                    raise BrowseRequestError(f"Invalid cursor: {exc}", 400) from exc
            ext = _reconcile_ext(url_ext=ext, outer_ext=outer_ext, cursor=issued, active=listing.active)
        else:
            ext = _reconcile_ext(url_ext=ext, outer_ext=outer_ext, cursor=None, active=listing.active)
        if ext is not None:
            filters = {**filters, "ext": ext}
            _cursor_safe(filters)
        sort_field = self._sort_field(sort_by)
        sort_dir = "ASC" if sort_order.lower() == "asc" else "DESC"
        mode = _listing_mode(parent_id, flatten)

        if parent_id is None and flatten:
            # The search partitions by connector, so it needs the grants too; a
            # provider that reads them per connector does so inside each page,
            # when it can read them there for this listing now.
            access = (await self.flatten_gate(RootGate(
                user_key=user_key, access=access, excluded=excluded, within=within, limit_apps=limit_apps, narrowed=None, v3=fresh,
            ), org_id=org_id)).access

            async def fetch_global(token: str | None, rows: int, skip: int = 0) -> SearchPage:
                self._decode_cursor(token, secret, user_id, org_id, mode=mode)
                if max_depth <= 1:
                    # Depth 1 from the root reaches the Apps alone and a search lists what lies below them: nothing is in
                    # reach, and a walk of zero hops is a query the graph store refuses.
                    return SearchPage(rows=[], total=0, counts_by_type={}, start_index=0, end_index=0,
                                      next_cursor=None, prev_cursor=None)
                return await search_page(
                    self.graph_provider,
                    user_key=user_key, user_id=user_id, org_id=org_id,
                    limit=rows, sort_field=sort_field, sort_dir=sort_dir,
                    filters=filters, cursor_token=token, secret=secret,
                    access=access, limit_apps=limit_apps,
                    # Depth counts from the root, and each App is one hop below it.
                    max_depth=max_depth - 1 if max_depth < 50 else 50,
                    skip=skip,
                    **({"exact_total": True} if exact_total else {}),
                )
            try:
                global_page = await self._walk_pages(fetch_global, cursor, page, limit, placing=True)
            except CursorError as exc:
                raise BrowseRequestError(f"Invalid cursor: {exc}", 400) from exc
            return global_page, None

        scope: dict[str, Any] | None = None

        async def fetch_single(token: str | None, rows: int) -> SearchPage:
            nonlocal scope
            page_cursor = self._decode_cursor(
                token, secret, user_id, org_id,
                mode=mode, parent_id=parent_id, parent_type=parent_type,
            )
            if page_cursor is not None and page_cursor.total is not None and (
                    (want_counts and page_cursor.counts_by_type is None) or (exact_total and page_cursor.total_capped)):
                # The listing was counted without per-type counts, so the cursor carries the total alone (or only up to its cap): counted again as if it had aged out.
                page_cursor = replace(page_cursor, total=None, total_capped=False, counted_at_ms=0)
            # The cursor decides sort and filters, so a page cannot resume a
            # keyset from an order that no longer applies.
            active = dict(page_cursor.filters or {}) if page_cursor else dict(filters)
            field = (page_cursor.sort_by if page_cursor else None) or sort_field
            order = (page_cursor.sort_order if page_cursor else None) or sort_dir
            reuse_total = page_cursor is not None and page_cursor.total is not None

            async def ask(after: dict[str, Any] | None, going: str, rows: int, *, counting: bool) -> dict[str, Any]:
                """The provider's answer for the rows past ``after`` (None: from the start); ``counting`` asks for the total."""
                if parent_id is None:
                    return await self.graph_provider.get_knowledge_hub_root_nodes_v2(
                        user_app_ids=access["gated_app_ids"],
                        # Apps are in no record group, and this filter only narrows
                        # collection-origin groups.
                        **{k: v for k, v in active.items() if k not in ("record_group_ids", "ext")},
                        user_key=user_key, org_id=org_id, limit=rows, sort_field=field, sort_dir=order,
                        after=after, direction=going, include_ids=want_counts and counting,
                    )
                start_type = _start_type(parent_type)
                exact = exact_total and counting
                async with exact_turn() if exact else contextlib.nullcontext():
                    page = await self.graph_provider.get_knowledge_hub_connector_page_v3(
                        app_id=parent_id if start_type == "app" else "",
                        org_id=org_id,
                        grantee_ids=access["grantee_ids"],
                        gated_app_ids=access["gated_app_ids"],
                        # Browsing stays inside one connector: the page reads that
                        # connector's grants, not every grant the user holds.
                        granted_ids=None,
                        user_key=user_key,
                        limit=rows,
                        flatten=flatten,
                        sort_field=field,
                        sort_dir=order,
                        after=after,
                        direction=going,
                        filters=_for_provider(active),
                        include_total=counting,
                        start_id=parent_id,
                        start_type=start_type,
                        include_scope=True,
                        via_parent_id=page_cursor.via_parent_id if page_cursor else None,
                        max_depth=max_depth,
                        **({"exact_total": True} if exact else {}),
                    )
                return {
                    "partitions": [{
                        "rows": page["rows"],
                        "hasMore": page["hasMore"],
                        "total": page["total"],
                        "ids": [],
                        "counts": page.get("counts"),
                        # A scan that stopped early says where it got to, and a capped total says so: both reach the cursor.
                        "resume": page.get("resume"),
                        "totalCapped": page.get("totalCapped"),
                    }],
                    "scope": page.get("scope"),
                }

            envelope = await ask(
                page_cursor.boundary.as_after() if page_cursor else None,
                page_cursor.direction if page_cursor else "next",
                rows, counting=page_cursor is None,
            )
            if page_cursor is not None and not reuse_total:
                # A carried total that aged out: the page's own query would count only the rows past its boundary, so the whole listing is
                # counted again with the same query and no boundary.
                whole = (await ask(None, "next", 1, counting=True))["partitions"][0]
                envelope["partitions"][0].update({k: whole.get(k) for k in ("total", "counts", "ids", "totalCapped")})
            scope = envelope.get("scope")
            return self._page_from_partition(
                envelope["partitions"][0], page_cursor, secret,
                filters=active, sort_field=field, sort_dir=order,
                parent_id=parent_id, parent_type=parent_type, mode=mode,
                user_id=user_id, org_id=org_id, want_counts=want_counts, limit_apps=limit_apps,
            )

        return await self._walk_pages(fetch_single, cursor, page, limit, browse=parent_id is not None and not flatten), scope

    async def _rows_to_items(self, rows: list[dict[str, Any]], user: Mapping[str, Any], user_key: str, org_id: str) -> list[NodeItem]:
        """The listing rows of a provider page as response items: collection roles, the item, its people and the viewer's own web address. One place, so a row the listing
        builds anywhere is the row ``get_nodes`` builds."""
        await self._stamp_collection_roles(rows, user_key, org_id)
        await learn_app_types(self.graph_provider, [row.get("connectorId") for row in rows])
        items = [self._doc_to_node_item(row) for row in rows]
        await self.attach_people(items, org_id, user_key)
        user_email = user.get('email')
        for item in items:
            if item.webUrl:
                item.webUrl = substitute_user_email(item.webUrl, user_email, item.connector)
        return items

    async def root_app_rows(
        self, user_id: str, org_id: str, gate: RootGate, app_ids: Iterable[str], *,
        sort_by: str, sort_order: str, q: str | None = None, node_types: list[str] | None = None, record_types: list[str] | None = None,
        origins: list[str] | None = None, connector_ids: list[str] | None = None, indexing_status: list[str] | None = None,
        created_at: dict[str, int | None] | None = None, updated_at: dict[str, int | None] | None = None,
        size: dict[str, int | None] | None = None, only_containers: bool = False, author_ids: list[str] | None = None,
        modifier_ids: list[str] | None = None,
    ) -> list[NodeItem]:
        """The rows the hub's ROOT listing shows for these apps and this viewer: the provider's root read (``get_knowledge_hub_root_nodes_v2``) over ``app_ids`` less
        what ``gate`` does not let through, with every filter the root read takes, in the request's order, built as ``get_nodes`` builds a row. Not a search: a search lists
        what lies below the apps. At most one read, of at most ``len(app_ids)`` rows."""
        ids = sorted(set(app_ids) & set(gate.access.get("gated_app_ids") or ()))
        if not ids:
            return []
        user = await self._viewer(user_id, org_id)
        if not user:
            return []
        user_key = user.get("_key")
        envelope = await self.graph_provider.get_knowledge_hub_root_nodes_v2(
            user_app_ids=ids, user_key=user_key, org_id=org_id, limit=len(ids), sort_field=self._sort_field(sort_by),
            sort_dir="ASC" if sort_order.lower() == "asc" else "DESC", after=None, direction="next", include_ids=False,
            search_query=q, node_types=node_types, record_types=record_types, indexing_status=indexing_status,
            created_at=created_at, updated_at=updated_at, size=size, origins=origins, connector_ids=connector_ids,
            only_containers=only_containers, author_ids=author_ids, modifier_ids=modifier_ids,
        )
        rows = envelope["partitions"][0]["rows"]
        return await self._rows_to_items(rows, user, user_key, org_id)

    def _only_signed_cursors(self, page: SearchPage, secret: bytes | None) -> SearchPage:
        """Hand out cursors only when they are signed.

        Walking to a `page` number builds cursors internally to step forward, so
        they exist either way, but an unsigned one must never leave the process,
        where it becomes an editable instruction about what to read next.
        """
        if secret is not None:
            return page
        return replace(page, next_cursor=None, prev_cursor=None, cursor_after=None)

    def _to_current_node(self, crumb: dict[str, Any] | None) -> CurrentNode | None:
        if not crumb or not crumb.get('id'):
            return None
        return CurrentNode(
            id=crumb['id'],
            name=crumb.get('name') or '',
            nodeType=crumb.get('nodeType') or '',
            subType=crumb.get('subType'),
        )

    async def warm_browse_plans(self) -> int:
        """Browse each kind of place once, as the UI does, for a sample user, and
        drop the answers: the database plans a statement the first time it sees
        it (seconds for the listing and the access check) and again when its
        statistics move, and this takes that cost off a person's click. The grants
        reads of a flat listing and the check of opening a record, which no browse
        makes, and the reads of a user's grants in other connectors, which only a
        user of several makes, are run beside them (``kh_warm_flat_reads``,
        ``check_record_access_with_details``). Returns how many browses were made."""
        sample, user_id, org_id = None, "", ""
        for candidate in await self.graph_provider.get_knowledge_hub_warm_samples():
            user_id, org_id = candidate["userId"], candidate["orgId"]
            # An App the user has switched off (demo data) leaves their gate: every browse under it would be refused.
            with for_org(org_id, job="kh_plan_keeper"):
                excluded = await self._excluded_apps(user_id, org_id)
            if candidate["appId"] not in excluded:
                sample = candidate
                break
        if sample is None:
            return 0
        try:
            with for_org(org_id, job="kh_plan_keeper"):
                user = await self._resolve_user(user_id, org_id)
                if user:
                    await self.graph_provider.kh_warm_flat_reads(user["_key"], sample["appId"])
        except Exception as exc:
            error_class.log_failure(self.logger, "kh_plan_keeper.flat_reads_failed", exc, level=logging.WARNING, include_error_text=False)
        if sample.get("recordId") is not None:
            try:
                with for_org(org_id, job="kh_plan_keeper"):
                    # No request deadline here, so the wait is bounded: a slow start must not hold up the browses below.
                    await asyncio.wait_for(
                        self.graph_provider.check_record_access_with_details(user_id, org_id, sample["recordId"]),
                        WARM_RECORD_OPEN_TIMEOUT_SECONDS,
                    )
            except Exception as exc:
                error_class.log_failure(self.logger, "kh_plan_keeper.record_open_failed", exc, level=logging.WARNING, include_error_text=False)
        full = ["counts", "permissions", "breadcrumbs", "availableFilters"]
        main = {"limit": 50, "sort_by": "updatedAt", "sort_order": "desc", "include": full}
        # Each set of filters, with or without counts, is a statement of its own to plan. The filters' values are parameters:
        # one origin plans for the other.
        root = {"limit": 20, "sort_by": "updatedAt", "sort_order": "desc"}
        collections = {"node_types": [NodeType.APP.value], "origins": [OriginType.COLLECTION.value], "flattened": False}
        requests: list[dict[str, Any]] = [
            main,
            {**root, "include": ["counts"]},
            root,  # the chat's mention menu
            {**root, **collections},  # the chat's collections and connectors tabs
            {**root, **collections, "include": ["counts"]},  # the collections page
            {**root, "origins": [OriginType.CONNECTOR.value], "flattened": False},  # the agent builder
        ]
        for parent_type, key in (("app", "appId"), ("recordGroup", "groupId"), ("record", "recordId")):
            if sample.get(key) is None:  # a collection's sample has no record group
                continue
            parent = {"parent_id": sample[key], "parent_type": parent_type}
            requests.append({**main, **parent})
            if parent_type != "record":
                requests.append({
                    **parent, "limit": 20, "sort_by": "name", "sort_order": "asc", "only_containers": True,
                    "include": full if parent_type == "recordGroup" else None,
                })
        for request in requests:
            try:
                # No request bound an org here: the keeper runs on its own, so each browse is bound to its sample's org.
                with for_org(org_id, job="kh_plan_keeper"):
                    await self.get_nodes(user_id=user_id, org_id=org_id, **request)
            except Exception as exc:
                self.logger.warning("knowledge hub plan warm-up request failed: %s", exc)
        return len(requests)

    async def _shared(self, key: tuple, compute: Callable[[], Awaitable[_T]]) -> _T:
        """``compute()``, shared with the other request of the same click while it
        runs (``IGraphDBProvider._kh_v3_shared``): the main pane and the sidebar ask
        for the same user and the same gate at the same moment. The answer is read,
        never changed."""
        share = getattr(type(self.graph_provider), "_kh_v3_shared", None)
        if not inspect.iscoroutinefunction(share):
            return await compute()
        return await self.graph_provider._kh_v3_shared(key, compute)

    async def _belongs_to(self, node_id: str, node_type: str | None, app_ids: frozenset[str]) -> bool:
        """Whether a browsed node is one of `app_ids` or sits inside one."""
        if not app_ids:
            return False
        if node_type in ("app", "kb"):
            return node_id in app_ids
        collection = CollectionNames.RECORD_GROUPS.value if node_type == "recordGroup" else CollectionNames.RECORDS.value
        doc = await self.graph_provider.get_document(node_id, collection)
        return bool(doc) and doc.get("connectorId") in app_ids

    @staticmethod
    async def _in_time(read: Awaitable[_T]) -> _T:
        """``read``, answered busy at the request's deadline: a store that hangs would hold it until the gateway gives up."""
        left = seconds_left()
        if left is None:
            return await read
        try:
            return await asyncio.wait_for(read, max(left, 0))
        except TimeoutError:
            if (seconds_left() or 0) > 0:
                raise  # the store's own
            raise KnowledgeHubListingBusy(timed_out=True) from None

    async def _viewer(self, user_id: str, org_id: str) -> dict[str, Any] | None:
        """The graph user of this request, read once for the requests of one click and within the request's deadline."""
        return await self._shared(("user", user_id, org_id), lambda: self._in_time(self._resolve_user(user_id, org_id)))

    async def _resolve_user(self, user_id: str, org_id: str) -> Any | None:
        """Resolve the graph user node from the external userId, in the request's org: a person in two orgs has one
        in each, and the browse's access context is built from it. An edition may override."""
        from app.edition_config import user_lookup_scope

        # A lookup that failed is not a missing user: the error reaches get_nodes, which answers busy or failed.
        return await get_caller_user(self.graph_provider, user_id, raise_on_error=True, **user_lookup_scope(org_id))

    def _has_flattening_filters(self, q: str | None, node_types: list[str] | None,
                                 record_types: list[str] | None, origins: list[str] | None,
                                 connector_ids: list[str] | None,
                                 indexing_status: list[str] | None,
                                 created_at: dict | None, updated_at: dict | None,
                                 size: dict | None, *, author_ids: list[str] | None = None, modifier_ids: list[str] | None = None) -> bool:
        """Check if any filters that should trigger flattened/recursive search are provided.

        These filters should return flattened results (all nested children):
        - q, nodeTypes, recordTypes, origins, connectorIds,
          createdAt, updatedAt, size, indexingStatus
        Note: sortBy and sortOrder are NOT included as they don't trigger flattening.

        This is only the FALLBACK computation used when the caller doesn't pass
        an explicit `flattened` flag — see get_nodes() for the precedence rule.
        """
        return any([q, node_types, record_types, origins, connector_ids,
                    indexing_status, created_at, updated_at, size, author_ids, modifier_ids])

    async def get_nodes(
        self,
        user_id: str,
        org_id: str,
        parent_id: str | None = None,
        parent_type: str | None = None,
        only_containers: bool = False,
        page: int = 1,
        limit: int = 50,
        sort_by: str = "updatedAt",
        sort_order: str = "desc",
        q: str | None = None,
        node_types: list[str] | None = None,
        record_types: list[str] | None = None,
        origins: list[str] | None = None,
        connector_ids: list[str] | None = None,
        indexing_status: list[str] | None = None,
        created_at: dict[str, int | None] | None = None,
        updated_at: dict[str, int | None] | None = None,
        size: dict[str, int | None] | None = None,
        flattened: bool | None = None,
        include: list[str] | None = None,
        record_group_ids: list[str] | None = None,
        depth: int | None = None,
        include_typed_records: bool = False,
        cursor: str | None = None,
        is_org_admin: bool | None = None,
        within_app_ids: Iterable[str] | None = None,
        author_ids: list[str] | None = None,
        modifier_ids: list[str] | None = None,
        listing: KnowledgeHubListing = NO_LISTING,
        ext: str | None = None,
        outer_ext: str | None = None,
        gate: RootGate | None = None,
    ) -> KnowledgeHubNodesResponse:
        """
        Get nodes for the Knowledge Hub unified browse API

        ``gate`` is a root gate the caller already settled for this same viewer (``named_gate``): a root listing uses it as is and does
        not read the viewer's access again. It is ignored below the root and for any other viewer.

        ``listing``, ``ext`` and ``outer_ext`` belong to an edition's listing extension (``kh_listing_ext``): ``ext`` is the
        request's own, ``outer_ext`` the one a limited root's cursor carried; the page's ``ext`` is them reconciled with the
        cursor's. Without an active listing none of them is used.

        `is_org_admin` is the caller's org role from the auth token; the root
        permissions block needs it because graph User nodes carry no role.

        `flattened` precedence: if the caller passes it explicitly (True or
        False), it always decides search-vs-browse mode. Only when it's
        omitted (None) do we fall back to computing it from which filters
        are present (see _has_flattening_filters).

        `within_app_ids` narrows a root listing or a global search to these
        Apps and collections before it is paged, so its pages, totals and
        counts cover only them (a connected app limited to whole sources). It
        is ignored below the root, where the start node decides what is listed.
        """
        filters_task: asyncio.Task | None = None
        permissions_task: asyncio.Task | None = None
        try:
            page = max(1, page)
            limit = min(max(1, limit), 200)  # Max 200

            # Get user key
            user = await self._viewer(user_id, org_id)
            if not user:
                return KnowledgeHubNodesResponse(
                    success=False,
                    error="User not found",
                    errorCode=404,
                    id=parent_id,
                    items=[],
                    pagination=PaginationInfo(
                        page=page, limit=limit, totalItems=0, totalPages=0,
                        hasNext=False, hasPrev=False
                    ),
                    filters=FiltersInfo(applied=AppliedFilters()),
                )
            user_key = user.get('_key')
            # Switched-off demo data leaves the gate, so a deep link into it
            # answers like a missing node, in any mode.
            excluded = await self._in_time(self._excluded_apps(user_id, org_id))

            # `flattened`, when explicitly passed by the caller, always wins.
            # Otherwise fall back to computing it from which filters are present
            # (any of q/nodeTypes/recordTypes/origins/connectorIds/indexingStatus/
            # createdAt/updatedAt/size triggers the flattened/recursive search).
            # An Author or Last modified by filter lists records only, from the whole subtree: a browse of one level would decide its rows under the
            # browse's scan bounds, before the access check, and a filter must not depend on what the reader cannot read.
            if author_ids or modifier_ids or listing.active:
                use_search_mode = True
            elif flattened is not None:
                use_search_mode = flattened
            else:
                use_search_mode = self._has_flattening_filters(
                    q, node_types, record_types, origins, connector_ids,
                    indexing_status, created_at, updated_at, size, author_ids=author_ids, modifier_ids=modifier_ids,
                )

            # Browse applies filters too: one query serves browse, flatten and
            # search.
            filters = {
                "search_query": q,
                "node_types": node_types,
                "record_types": record_types,
                "indexing_status": indexing_status,
                "created_at": created_at,
                "updated_at": updated_at,
                "size": size,
                "origins": origins,
                "connector_ids": connector_ids,
                "author_ids": author_ids,
                "modifier_ids": modifier_ids,
                "record_group_ids": record_group_ids,
                "only_containers": only_containers,
            }
            # Who the user is, resolved once: the listing queries, the global
            # search and the filter options all gate on this same answer, and
            # asking three times would let them disagree.
            if gate is None or parent_id is not None or gate.user_key != user_key:
                gate = await self.root_gate(
                    user_key=user_key, org_id=org_id, excluded=excluded, parent_id=parent_id,
                    within_app_ids=within_app_ids, connector_ids=connector_ids,
                )
            access, excluded, within, limit_apps = gate.access, gate.excluded, gate.within, gate.limit_apps
            if gate.narrowed is not None:
                # Carried in the cursor too, so a later page keeps to the same Apps,
                # beside the limit they came from.
                filters["connector_ids"] = gate.narrowed
            # The filter options and the context permissions read neither the
            # page nor each other, so they run beside it rather than after it.
            if include and 'availableFilters' in include:
                filters_task = asyncio.create_task(self._get_available_filters(user_key, org_id, access))
            if include and 'permissions' in include:
                permissions_task = asyncio.create_task(self._get_permissions(
                    user_key, org_id, parent_id, parent_type, is_org_admin=is_org_admin,
                ))
            preparing = False
            can_count = await self.graph_provider.kh_exact_totals() is True
            exact_total = can_count and bool(include and 'exactTotal' in include)
            try:
                page_result, scope = await self._v2_nodes(
                    user_id=user_id,
                    user_key=user_key,
                    org_id=org_id,
                    access=access,
                    excluded=excluded,
                    parent_id=parent_id,
                    parent_type=parent_type,
                    limit=limit,
                    page=page,
                    cursor=cursor,
                    sort_by=sort_by,
                    sort_order=sort_order,
                    filters=filters,
                    flatten=use_search_mode,
                    want_counts=bool(include and 'counts' in include),
                    exact_total=exact_total,
                    max_depth=max(1, depth) if depth else 50,
                    within=within,
                    limit_apps=limit_apps,
                    **({"fresh": True} if gate.v3 else {}),
                    **({"listing": listing, "ext": ext, "outer_ext": outer_ext} if listing.active or ext or outer_ext else {}),
                )
            except KnowledgeHubListingTooLarge as too_large:
                # 422: the request is fine, the view is too wide; the message says to open a folder.
                raise BrowseRequestError(str(too_large), 422) from too_large
            except KnowledgeHubListingBusy as busy:
                raise BrowseRequestError(str(busy), 503) from busy
            except KnowledgeHubListingNotReady:
                # The source holds nodes its copy has not reached yet (the provider refuses only a start the user may open): an empty page that says so, no cursor
                # to page on with. Nothing is listed, so nothing is shown that the user may not read.
                preparing = True
                page_result, scope = SearchPage(rows=[], total=0, counts_by_type={}, start_index=0, end_index=0, next_cursor=None, prev_cursor=None), None

            # The start node's own admission decides this, and the 404 body is
            # constant: naming the node, or its type, would confirm it exists
            # to someone who may not see it.
            if scope is not None and not scope.get('admitted'):
                raise BrowseRequestError("Node not found", 404)

            # Browsing with the wrong type in the URL is a 400. A folder *is* a
            # record in the graph, so those two are one type here: comparing
            # the raw values would reject every folder browse.
            actual_type = ((scope or {}).get('currentNode') or {}).get('nodeType')
            if parent_type and actual_type:
                same = {'folder': 'record'}
                if same.get(actual_type, actual_type) != same.get(parent_type, parent_type):
                    raise BrowseRequestError(
                        f"Node type mismatch: node '{parent_id}' is not '{parent_type}', "
                        f"it is '{actual_type}'. Use /nodes/{actual_type}/{parent_id} instead.",
                        400,
                    )

            # Whether more rows exist is known either way; only the cursors
            # themselves are withheld from a caller that pages by number.
            has_next = page_result.next_cursor is not None
            has_prev = page_result.prev_cursor is not None
            page_result = self._only_signed_cursors(page_result, await self._get_cursor_secret())

            items = await self._rows_to_items(page_result.rows, user, user_key, org_id)
            total_count = page_result.total or 0

            available_filters = await filters_task if filters_task is not None else None

            total_pages = (total_count + limit - 1) // limit if total_count > 0 else 0
            current_node = self._to_current_node((scope or {}).get('currentNode'))
            parent_node = self._to_current_node((scope or {}).get('parentNode'))

            # The cursor decided the filters and the sort. The response has to
            # say so, or a bare next page looks like a different query.
            applied_filters = await self._applied_filters(
                cursor, user_id, org_id,
                q=q, node_types=node_types, record_types=record_types,
                origins=origins, connector_ids=connector_ids, author_ids=author_ids, modifier_ids=modifier_ids,
                indexing_status=indexing_status, created_at=created_at,
                updated_at=updated_at, size=size,
                sort_by=sort_by, sort_order=sort_order,
            )
            # ``authorIds`` is echoed as sent (format-checked, distinct, at most 20 by the route): no lookup of whether an id
            # names anyone, so the echo depends only on the request.

            # Build filters info (without available filters initially)
            filters_info = FiltersInfo(applied=applied_filters)

            # Build response
            response = KnowledgeHubNodesResponse(
                success=True,
                id=parent_id,
                currentNode=current_node,
                parentNode=parent_node,
                items=items,
                pagination=PaginationInfo(
                    limit=limit,
                    totalItems=total_count,
                    totalCapped=page_result.total_capped,
                    exactTotalAvailable=page_result.total_capped and can_count and not exact_total,
                    hasNext=has_next,
                    hasPrev=has_prev,
                    startIndex=page_result.start_index,
                    endIndex=page_result.end_index,
                    currentPageItems=len(items),
                    nextCursor=page_result.next_cursor,
                    prevCursor=page_result.prev_cursor,
                    # Legacy, and meaningless once the caller pages by cursor.
                    page=page if cursor is None else None,
                    totalPages=total_pages if cursor is None else None,
                ),
                filters=filters_info,
            )

            response.offer_cursors(page_result.cursor_after)

            # Fetch typed records if requested (for LLM context enrichment)
            if page_result.not_ready:
                response.notReady = page_result.not_ready
            if preparing:
                response.preparing = True

            if include_typed_records and items:
                record_ids = [
                    item.id for item in items
                    if item.nodeType in (NodeType.RECORD, NodeType.FOLDER)
                ]
                if record_ids:
                    try:
                        response.typed_records = await self.graph_provider.get_typed_records_batch(
                            record_ids
                        )
                    except Exception as e:
                        self.logger.warning("Failed to fetch typed records: %s", e)

            # Add optional expansions
            if include:
                if 'availableFilters' in include:
                    # Add available filters only when requested
                    response.filters.available = available_filters

                if 'breadcrumbs' in include and scope:
                    # The placement trail: an ancestor the user cannot open is
                    # replaced by where the node actually appears, never named.
                    response.breadcrumbs = [
                        BreadcrumbItem(
                            id=crumb['id'],
                            name=crumb.get('name') or '',
                            nodeType=crumb.get('nodeType') or '',
                            subType=crumb.get('subType'),
                        )
                        for crumb in (scope.get('breadcrumbs') or [])
                        if crumb.get('id')
                    ]

                if 'counts' in include:
                    # Whole-result counts, taken on the first page and then
                    # carried in the cursor, so they agree with the total.
                    type_counts = page_result.counts_by_type or {}

                    # Map nodeType to display label
                    label_map = {
                        'app': 'apps',
                        'folder': 'folders',
                        'recordGroup': 'groups',
                        'record': 'records',
                    }

                    count_items = [
                        CountItem(
                            label=label_map.get(node_type, node_type),
                            count=count
                        )
                        for node_type, count in sorted(type_counts.items())
                    ]

                    response.counts = CountsInfo(
                        items=count_items,
                        total=total_count,  # Use actual total count, not paginated length
                        capped=page_result.total_capped,
                    )

                if permissions_task is not None:
                    response.permissions = await permissions_task

            return response

        except BrowseRequestError as request_error:
            if listing.active and request_error.status_code >= HTTP_SERVER_ERROR:
                error_class.log_failure(self.logger, "knowledge_hub.listing.unavailable", request_error, include_error_text=False)
                return self._refusal(parent_id, page, limit, str(listing.unavailable().detail), 503)
            self.logger.warning("⚠️ Browse request refused: %s", request_error.message)
            return self._refusal(parent_id, page, limit, request_error.message, request_error.status_code)
        except SecretUnavailable:
            # The cursor key cannot be read (wrong SECRET_KEY): a 503 that says so, not a failed listing.
            raise
        except Exception as e:
            if listing.active:
                # Whatever the cause, an extended listing answers one way, so the answer tells nothing of why.
                error_class.log_failure(self.logger, "knowledge_hub.listing.failed", e, include_error_text=False)
                return self._refusal(parent_id, page, limit, str(listing.unavailable().detail), 503)
            busy = listing_busy(e)
            if busy is not None or is_out_of_memory(e):
                # Some other statement of this request found the transaction pool spent, or the deadline passed inside the batch check:
                # a retry, not a failure.
                return self._refusal(parent_id, page, limit, str(busy or KnowledgeHubListingBusy()), 503)
            if error_class.retry_later(e):
                # The graph store dropped the connection, timed out or is restarting: the web app asks again on a 503.
                self.logger.warning("Knowledge hub listing: the graph store could not answer (%s)", error_class.innermost_type(e))
                return self._refusal(parent_id, page, limit, DATABASE_UNREACHABLE, 503)
            self.logger.error("❌ Failed to get nodes: %s", e, exc_info=True)
            return KnowledgeHubNodesResponse(
                success=False,
                error=action_failed("open this collection"),
                errorCode=500,
                id=parent_id,
                items=[],
                pagination=PaginationInfo(
                    page=page, limit=limit, totalItems=0, totalPages=0,
                    hasNext=False, hasPrev=False
                ),
                filters=FiltersInfo(applied=AppliedFilters()),
            )
        finally:
            for task in (filters_task, permissions_task):
                if task is None:
                    continue
                if not task.done():
                    task.cancel()
                elif not task.cancelled():
                    task.exception()  # retrieved, so a discarded failure is not logged as unhandled

    @staticmethod
    def _refusal(parent_id: str | None, page: int, limit: int, message: str, code: int) -> KnowledgeHubNodesResponse:
        """The empty failure response for a request this service can explain (``message`` is written for a reader)."""
        return KnowledgeHubNodesResponse(
            success=False,
            error=message,
            errorCode=code,
            id=parent_id,
            items=[],
            pagination=PaginationInfo(
                page=page, limit=limit, totalItems=0, totalPages=0,
                hasNext=False, hasPrev=False
            ),
            filters=FiltersInfo(applied=AppliedFilters()),
        )

    async def _get_available_filters(
        self,
        user_key: str,
        org_id: str,
        access: dict[str, list[str]] | None = None,
    ) -> AvailableFilters:
        """The static filter enums, plus the sources this user can actually open.

        The sources are the same `gated_app_ids` the listing queries admit, read
        back through the root listing so the label and type come from the row
        the user would see, already ordered case-insensitively by name. That
        keeps them org-scoped and includes collections and Apps reached only
        through a grantee's permission.

        `get_knowledge_hub_filter_options` stays for its other callers (the
        agent catalog and the chat bridge), which ask a different question.
        """
        try:
            if access is None:
                access = await self.graph_provider.get_knowledge_hub_access_context_v2(
                    user_key=user_key, org_id=org_id
                )

            app_options: list[FilterOption] = []
            if access.get("gated_app_ids"):
                listing = await self.graph_provider.get_knowledge_hub_root_nodes_v2(
                    user_key=user_key,
                    org_id=org_id,
                    user_app_ids=access["gated_app_ids"],
                    limit=_MAX_FILTER_SOURCES,
                    names_only=True,
                )
                app_options = [
                    FilterOption(
                        id=row["id"],
                        label=row.get("name") or row["id"],
                        connectorType=row.get("connector") or row.get("origin"),
                    )
                    for row in listing["partitions"][0]["rows"]
                ]

            # Node type labels mapping
            node_type_labels = {
                NodeType.FOLDER: "Folder",
                NodeType.RECORD: "File",
                NodeType.RECORD_GROUP: "Drive/Root",
                NodeType.APP: "Connector",
            }

            return AvailableFilters(
                nodeTypes=[
                    FilterOption(
                        id=nt.value,
                        label=node_type_labels.get(nt, nt.value)
                    )
                    for nt in NodeType
                ],
                recordTypes=[
                    FilterOption(
                        id=rt.value,
                        label=self._format_enum_label(rt.value)
                    )
                    for rt in RecordType
                ],
                origins=[
                    FilterOption(
                        id=ot.value,
                        label="Collection" if ot == OriginType.COLLECTION else "External Connector"
                    )
                    for ot in OriginType
                ],
                connectors=app_options,
                indexingStatus=[
                    FilterOption(
                        id=status.value,
                        label=self._format_enum_label(status.value, {"AUTO_INDEX_OFF": "Manual Indexing"})
                    )
                    for status in ProgressStatus
                ],
                sortBy=[
                    FilterOption(
                        id=sf.value,
                        label=self._format_enum_label(sf.value, {"createdAt": "Created Date", "updatedAt": "Modified Date"})
                    )
                    for sf in SortField
                ],
                sortOrder=[
                    FilterOption(
                        id=so.value,
                        label="Ascending" if so == SortOrder.ASC else "Descending"
                    )
                    for so in SortOrder
                ]
            )
        except Exception as e:
            self.logger.error(f"Failed to get available filters: {e}")
            return AvailableFilters()

    async def _get_permissions(
        self,
        user_key: str,
        org_id: str,
        parent_id: str | None,
        parent_type: str | None = None,
        *,
        is_org_admin: bool | None = None,
    ) -> PermissionsInfo | None:
        """Get user permissions for the current context. Returns None if user has no permission."""
        if not parent_id and is_org_admin is not None:
            # The providers' root branch reads role/orgRole off the graph User,
            # which is never written there, so it answers MEMBER for every admin.
            return PermissionsInfo(
                role="ADMIN" if is_org_admin else "MEMBER",
                canUpload=is_org_admin,
                canCreateFolders=is_org_admin,
                canEdit=is_org_admin,
                canDelete=is_org_admin,
                canManagePermissions=is_org_admin,
            )
        try:
            perm_data = await self.graph_provider.get_knowledge_hub_context_permissions(
                user_key=user_key,
                org_id=org_id,
                parent_id=parent_id,
                parent_type=parent_type,
            )

            # If role is None, user has no permission - return None
            role = perm_data.get('role')
            if role is None:
                return None

            return PermissionsInfo(
                role=role,
                canUpload=perm_data.get('canUpload', False),
                canCreateFolders=perm_data.get('canCreateFolders', False),
                canEdit=perm_data.get('canEdit', False),
                canDelete=perm_data.get('canDelete', False),
                canManagePermissions=perm_data.get('canManagePermissions', False),
                collectionRole=await self._collection_role(user_key, org_id, parent_id, parent_type),
            )

        except Exception as e:
            self.logger.error(f"❌ Failed to get permissions: {str(e)}")
            self.logger.error(traceback.format_exc())
            # Return None on error (no permission granted)
            return None

    async def _collection_role(
        self, user_key: str, org_id: str, parent_id: str | None, parent_type: str | None,
    ) -> str | None:
        """The user's role on the collection a node is in, from the same check restore uses.

        The context role ranks record permissions inside a folder, which has no
        FILEORGANIZER, so it can't say who may open the collection's trash.
        """
        if not parent_id or parent_type not in ("app", "folder", "record"):
            return None
        try:
            kb_id = parent_id
            if parent_type != "app":
                doc = await self.graph_provider.get_document(parent_id, CollectionNames.RECORDS.value)
                if not isinstance(doc, dict) or doc.get("orgId") != org_id:
                    return None
                kb_id = doc.get("connectorId")
            if not kb_id:
                return None
            role = await self.graph_provider.get_user_kb_permission(kb_id, user_key, org_id=org_id)
            return role if isinstance(role, str) else None
        except Exception as e:
            self.logger.warning("Could not read the collection role for %s: %s", parent_id, e)
            return None

    async def named_node_items(self, user_id: str, org_id: str, nodes: Iterable[NamedNode]) -> list[NodeItem]:
        """The record groups, folders and files among ``nodes`` as listing rows.
        Apps are left out: the root listing reads them with their grants."""
        user = await self._viewer(user_id, org_id)
        user_email = (user or {}).get("email")
        rows: list[dict[str, Any]] = []
        extras: list[Mapping[str, Any]] = []
        for node in nodes:
            if node.node_type == "app":
                continue
            extras.append(node.extra)
            doc = node.doc
            rows.append({
                "id": node.id,
                "name": node.name,
                "nodeType": node.node_type,
                "origin": "COLLECTION" if node.in_collection else "CONNECTOR",
                "connector": doc.get("connectorName"),
                "connectorName": doc.get("connectorName"),
                "connectorId": doc.get("connectorId"),
                "recordType": doc.get("recordType"),
                "recordGroupType": doc.get("groupType"),
                "indexingStatus": doc.get("indexingStatus"),
                "reason": doc.get("reason"),
                "uploadedBy": doc.get("uploadedBy"),
                "embedDone": doc.get("embedDone"),
                "embedTotal": doc.get("embedTotal"),
                "createdAt": node.created_at or 0,
                "updatedAt": node.updated_at or 0,
                "sizeInBytes": doc.get("sizeInBytes"),
                "mimeType": doc.get("mimeType"),
                "extension": doc.get("extension"),
                "webUrl": doc.get("webUrl"),
                "hideWeburl": doc.get("hideWeburl"),
                # A container opens whether or not it holds anything; a file is
                # listed without the extra read that would tell.
                "hasChildren": node.node_type in ("recordGroup", "folder"),
            })
        if user and user.get("_key"):
            await self._stamp_collection_roles(rows, user["_key"], org_id)
        await learn_app_types(self.graph_provider, [row.get("connectorId") for row in rows])
        items = [self._doc_to_node_item(row) for row in rows]
        for item, extra in zip(items, extras, strict=True):
            # Set after the row is built, and never over a field the row has: a node cannot change what the listing says of it.
            for key, value in extra.items():
                if key in NodeItem.model_fields:
                    raise ValueError("a named node's extra field names a field the row already has")
                setattr(item, key, value)
        for item in items:
            if item.webUrl:
                item.webUrl = substitute_user_email(item.webUrl, user_email, item.connector)
        return items

    async def apply_named_fields(self, items: list[NodeItem], fields: Mapping[str, Mapping[str, Any]], user_id: str, org_id: str) -> None:
        """The fields a listing row carries beyond the document of its node (the connector, the size and extension, the parent it is listed under), set on the rows of a page assembled
        outside :meth:`get_nodes`, as the providers' own rows hold them."""
        user = await self._viewer(user_id, org_id)
        user_email = (user or {}).get("email")
        for item in items:
            row = fields.get(item.id)
            if not row:
                continue
            for key in ("connector", "connectorId", "sizeInBytes", "extension", "sharingStatus"):
                if key in row:
                    setattr(item, key, row[key])
            if "isInternal" in row:
                item.isInternal = bool(row["isInternal"])
            if row.get("parentId") and row.get("parentType"):
                item.parentId = row["parentId"]
                item.parent = ParentRef(id=row["parentId"], nodeType=row["parentType"], name=row.get("parentName"))
            if item.webUrl:
                item.webUrl = substitute_user_email(item.webUrl, user_email, item.connector)

    async def attach_people_for_user(self, items: list[NodeItem], user_id: str, org_id: str) -> None:
        """:meth:`attach_people` for a page assembled outside :meth:`get_nodes`, by the token's ``userId``."""
        user = await self._viewer(user_id, org_id)
        await self.attach_people(items, org_id, (user or {}).get("_key"))

    async def attach_people(self, items: list[NodeItem], org_id: str, user_key: str | None) -> None:
        """Author and Last modified by on the record rows of one listed page, from one people read; folders, groups
        and apps get neither. The rows are already the viewer's. People are display data: a failed read leaves them
        out (logged) and never fails the listing."""
        records = [item for item in items if item.nodeType == NodeType.RECORD]
        if not records:
            return
        people = await read_people(
            [item.id for item in records], graph_provider=self.graph_provider, org_id=org_id, logger=self.logger,
        )
        if people is None:
            return
        viewer = frozenset([user_key] if user_key else [])
        for item in records:
            view = people_view(people.get(item.id), viewer)
            item.author = PersonRef(**view["author"]) if view["author"] else None
            item.lastModifiedBy = PersonRef(**view["lastModifiedBy"]) if view["lastModifiedBy"] else None

    @staticmethod
    def _shown_web_url(doc: dict[str, Any], doc_id: str, node_type: NodeType) -> str | None:
        """A node's link: none when it hides it; for a source whose links spell folders, a record's own page (none for
        a group); an App's own page, which the listing builds from its id and no source ever stores."""
        if node_type == NodeType.APP:
            url = doc.get('webUrl')
            return url if isinstance(url, str) and url == f"/app/{doc_id}" else None
        return answered_link(
            doc.get('webUrl'), doc.get('hideWeburl'), doc.get('connectorName'), doc_id or None,
            connector_id=doc.get('connectorId'), is_record=node_type in (NodeType.RECORD, NodeType.FOLDER),
        )

    def _doc_to_node_item(self, doc: dict[str, Any]) -> NodeItem:
        """Convert a database document to a NodeItem"""
        # Extract ID - prefer 'id' field, fallback to '_key' or parse from '_id'
        doc_id = doc.get('id')
        if not isinstance(doc_id, str) or not doc_id.strip():
            if doc.get('_key'):
                doc_id = doc['_key']
            elif doc.get('_id'):
                _id_value = doc['_id']
                if isinstance(_id_value, str) and '/' in _id_value:
                    doc_id = _id_value.split('/', 1)[1]
                else:
                    doc_id = _id_value
            else:
                doc_id = ''

        node_type_str = doc.get('nodeType', 'record')
        try:
            node_type = NodeType(node_type_str)
        except ValueError:
            node_type = NodeType.RECORD

        # Get origin
        origin_str = doc.get('origin', 'COLLECTION')
        origin = OriginType.COLLECTION if origin_str == 'COLLECTION' else OriginType.CONNECTOR

        # Convert userRole to ItemPermission if present
        permission = None
        user_role = doc.get('userRole')
        if user_role:
            # Handle case where userRole might be a list (defensive safeguard)
            if isinstance(user_role, list):
                user_role = user_role[0] if user_role else None
            if user_role:
                permission = self._role_to_permission(user_role)

        # The parent's id, type and name travel with the row, so a search hit
        # renders "in <folder>" without a second lookup. Without the type a
        # client cannot build the parent's own URL.
        parent = None
        if doc.get('parentId') and doc.get('parentType'):
            parent = ParentRef(
                id=doc['parentId'],
                nodeType=doc['parentType'],
                name=doc.get('parentName'),
            )

        # Build NodeItem
        return NodeItem(
            id=doc_id,
            name=doc.get('name', ''),
            nodeType=node_type,
            parentId=doc.get('parentId'),
            parent=parent,
            origin=origin,
            connector=doc.get('connector'),
            connectorId=doc.get('connectorId'),
            recordType=doc.get('recordType'),
            recordGroupType=doc.get('recordGroupType'),
            indexingStatus=doc.get('indexingStatus'),
            reason=doc.get('reason'),
            uploadedBy=doc.get('uploadedBy'),
            **_embed_progress(doc),
            createdAt=doc.get('createdAt', 0),
            updatedAt=doc.get('updatedAt', 0),
            sizeInBytes=doc.get('sizeInBytes'),
            mimeType=doc.get('mimeType'),
            extension=doc.get('extension'),
            webUrl=self._shown_web_url(doc, doc_id, node_type),
            hasChildren=doc.get('hasChildren', False),
            previewRenderable=doc.get('previewRenderable'),
            permission=permission,
            sharingStatus=doc.get('sharingStatus'),
            isInternal=bool(doc.get('isInternal', False)),
            isPlaceholder=bool(doc.get('isPlaceholder', False)),
        )


    async def _stamp_collection_roles(self, rows: list[dict], user_key: str, org_id: str | None = None) -> None:
        """The listing leaves userRole off everything below an App. Collection
        content inherits flat from its collection, so its role is the caller's
        role on that collection, and the collections page gates edit and delete
        on it. One lookup per collection on the page, all at once."""
        kb_ids = list({
            row.get('connectorId') for row in rows
            if row.get('origin') == 'COLLECTION' and row.get('nodeType') != 'app'
            and not row.get('userRole') and row.get('connectorId')
        })
        roles = dict(zip(kb_ids, await asyncio.gather(*(
            self.graph_provider.get_user_kb_permission(kb_id, user_key, org_id=org_id) for kb_id in kb_ids
        ))))
        for row in rows:
            if row.get('connectorId') in roles and row.get('nodeType') != 'app' and not row.get('userRole'):
                row['userRole'] = roles[row['connectorId']]

    def _role_to_permission(self, role: str) -> ItemPermission:
        """
        Convert a user role string to ItemPermission object with computed flags.

        Permission hierarchy:
        - OWNER: Full control (edit + delete all)
        - EDITOR: Can edit content
        - WRITER: Can edit and delete folders/records
        - COMMENTER, READER: Read-only (no edit, no delete)
        """
        role_upper = role.upper() if role else ''

        # Determine edit and delete permissions based on role
        can_edit = role_upper in ['OWNER', 'WRITER']
        can_delete = role_upper in ['OWNER', 'WRITER']

        return ItemPermission(
            role=role,
            canEdit=can_edit,
            canDelete=can_delete,
        )

    def _format_enum_label(self, value: str, special_cases: dict[str, str] | None = None) -> str:
        """
        Convert enum value to human-readable label.

        Handles both UPPER_SNAKE_CASE and camelCase:
        - "FILE_NAME" → "File Name"
        - "createdAt" → "Created At"
        - "autoIndexOff" → "Auto Index Off"

        Args:
            value: The enum value to format
            special_cases: Optional dict of special case mappings that differ from generic formatting

        Returns:
            Human-readable label
        """
        if special_cases and value in special_cases:
            return special_cases[value]

        # Handle camelCase by inserting space before uppercase letters
        # Insert space before uppercase letters that follow lowercase letters
        spaced = re.sub(r'([a-z])([A-Z])', r'\1 \2', value)
        # Replace underscores with spaces
        spaced = spaced.replace("_", " ")
        # Title case each word
        return spaced.title()
