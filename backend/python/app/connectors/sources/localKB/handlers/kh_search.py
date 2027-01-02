"""One page of a global knowledge hub search, one query per connector.

The user's grants are bucketed by connector, each connector returns one page of
what the user may see, and those pages are merged into one ordered page.

Access is resolved per page, never carried in the cursor: the grantees and the
connector list are recomputed on every request, so a grant removed between two
pages takes effect on the next one, and a cursor's connector positions are
resolved against the list *this* request discovered. The cursor carries where
the page stopped, not what the user may see.

A failed connector fails the request: a page assembled from the connectors that
answered looks like a complete one, and the rows it omits are indistinguishable
from rows the user has no access to.
"""

from __future__ import annotations

import asyncio
import time
import weakref
from collections import Counter
from collections.abc import Callable  # noqa: TC003
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from app.connectors.sources.localKB.handlers.kh_merge import (
    PartitionFeed,
    key_for,
    merge_pages,
)
from app.exceptions.graph_db_exceptions import (
    KnowledgeHubListingBusy,
    KnowledgeHubListingNotReady,
    KnowledgeHubListingTooLarge,
)
from app.utils.env_config import env_int
from app.utils.kh_cursor import (
    Boundary,
    CursorError,
    KnowledgeHubCursor,
    LivePartitions,
    decode,
    encode,
)
from app.utils.request_deadline import seconds_left

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from contextlib import AbstractAsyncContextManager

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# Connector queries one search page runs at once: a tenant can have hundreds of
# connectors, and each page would otherwise put all their queries on the graph
# together. A caller can pass another positive limit, or None for no cap.
DEFAULT_MAX_CONCURRENCY = 8

# Connector queries all the searches of this process run at once. Each holds
# transaction memory from the one pool the database has, and searches that each
# keep under the cap above still add up past it: the pool runs out and every
# search in it is refused. Past this many, a query waits for a turn, at most
# until its request's deadline (then the search is answered busy). 0: no limit.
SHARED_MAX_CONCURRENCY = env_int("KH_LISTING_PAGES_MAX", 8)
_shared_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()

# Exact totals this process counts at once, one connector or folder each, apart from the turns above: a count can keep a few cores of the database busy
# for seconds, so those of many users wait for each other, and a page waits for none of them.
EXACT_MAX_CONCURRENCY = 2
_exact_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


@dataclass(frozen=True)
class SearchPage:
    rows: list[dict[str, Any]]
    total: int | None
    counts_by_type: dict[str, int] | None
    start_index: int
    end_index: int
    next_cursor: str | None
    prev_cursor: str | None
    # ``total`` may not be exact (usually lower; see ``totalCapped`` in the API spec).
    total_capped: bool = False
    # Connectors left out of this page because their copy in the typed graph is not made yet (the others are listed).
    not_ready: list[str] = field(default_factory=list)
    # The cursor to go on with when this page has no rows because the scan stopped at a bound; None on every other page.
    scan_cursor: str | None = None
    # Of the rows a read was asked to pass over before its page (``skip``), how many it passed: fewer when the listing ends or a scan stops at a bound first.
    skipped: int = 0
    # Where a page placed past every row it was asked to pass over starts: the cursor a read of that page alone resumes from.
    placed_cursor: str | None = None
    # The cursor that goes on after the first ``count`` of ``rows``: for a caller that shows fewer than it read.
    cursor_after: Callable[[int], str] | None = None


def _connector_key(app_id: str) -> str:
    return f"CONNECTOR:{app_id}"


async def search_page(
    provider: IGraphDBProvider,
    *,
    user_key: str,
    user_id: str,
    org_id: str,
    limit: int,
    sort_field: str = "name",
    sort_dir: str = "ASC",
    filters: dict[str, Any] | None = None,
    cursor_token: str | None = None,
    secret: str | bytes | None = None,
    access: dict[str, Any] | None = None,
    max_concurrency: int | None = DEFAULT_MAX_CONCURRENCY,
    limit_apps: list[str] | None = None,
    max_depth: int = 50,
    skip: int = 0,
    exact_total: bool = False,
) -> SearchPage:
    """Assemble one page. A bad cursor raises `CursorError`; the caller answers 400.

    ``skip``: the rows before the page that this read passes over (going forward only), read in the same query as the page: a numbered page placed in
    one read instead of a read of the rows before it and another of the page. Only the page's own rows are named and returned.

    ``exact_total`` (a provider with ``kh_exact_totals``): the total counts every row; one that the cursor carries as a lower bound is counted again.

    ``sort_field`` and ``sort_dir`` are the provider's own names, the same ones
    the query's comparator uses, so nothing re-maps them between the cursor and
    the query.
    """
    cursor = None
    if cursor_token:
        cursor = decode(
            cursor_token, secret, expected_user_id=user_id, expected_org_id=org_id
        ).with_fresh_counts()
        if exact_total and cursor.total_capped:
            cursor = replace(cursor, total=None, total_capped=False, counts_by_type=None, counted_at_ms=0)
        # The cursor decides sort and filters; only `include` comes from the
        # request. A page that honoured a conflicting sort would resume a
        # keyset from an order that no longer applies and silently skip rows.
        filters = cursor.filters or {}
        sort_field = cursor.sort_by or sort_field
        sort_dir = cursor.sort_order or sort_dir

    filters = dict(filters or {})
    # `ext` belongs to the cursor alone: no provider is given it.
    provider_filters = {k: v for k, v in filters.items() if k != "ext"}
    direction = cursor.direction if cursor else "next"
    if skip and direction != "next":
        raise ValueError("skip places a page going forward only")
    descending = sort_dir.upper() == "DESC"

    # Grants grouped by connector. A provider that reads them per connector
    # does so inside each page, all at once, rather than in one statement that
    # has to finish before any page can start. Otherwise an access dict that
    # lacks the grouping is read again here.
    grants_read: dict[str, list[str]] | None = None
    if access is not None and access.get("by_connector") is None and access.get("gated_app_ids") is not None \
            and getattr(provider, "kh_grants_per_connector", False) is True:
        grants_read = {}
        connectors = sorted(access["gated_app_ids"])
    else:
        if access is None or access.get("by_connector") is None:
            access = await provider.get_knowledge_hub_access_v3(
                user_key=user_key, org_id=org_id,
            )
        connectors = sorted(access["by_connector"])
    wanted = filters.get("connector_ids")
    if wanted:
        allowed = set(wanted)
        connectors = [app_id for app_id in connectors if app_id in allowed]
    keys = [_connector_key(app_id) for app_id in connectors]
    # A connector not ready when the listing began stays out of every page of it, ready or not since: its rows before the boundary would never be
    # read, and the total carried from the first page does not count it. A new listing (no cursor) takes it in.
    left_out = set(cursor.not_ready or ()) if cursor else set()
    targets = [app_id for app_id in _targets(connectors, keys, cursor) if app_id not in left_out]

    # The total is counted once, on the first page, and then carried in the
    # cursor. A node belongs to one connector, so the counts sum to the total.
    reuse_total = cursor is not None and cursor.total is not None
    # A carried total that aged out: the page's own query would count only the rows past its boundary, so the whole listing is counted again.
    recount = cursor is not None and not reuse_total
    results = await _run(
        provider, targets,
        org_id=org_id, access=access, limit=limit + skip,
        sort_field=sort_field, sort_dir=sort_dir, filters=provider_filters,
        after=cursor.boundary.as_after() if cursor else None,
        direction=direction, include_total=not reuse_total and not recount,
        max_concurrency=max_concurrency,
        user_key=user_key, grants_read=grants_read, max_depth=max_depth, exact_total=exact_total,
    )
    counted = results
    if recount:
        recounted = [app_id for app_id in connectors if app_id not in left_out]
        counted = await _run(
            provider, recounted,
            org_id=org_id, access=access, limit=1,
            sort_field=sort_field, sort_dir=sort_dir, filters=provider_filters,
            after=None, direction="next", include_total=True,
            max_concurrency=max_concurrency,
            user_key=user_key, grants_read=None if grants_read is None else {}, max_depth=max_depth, exact_total=exact_total,
        )
    if grants_read is not None:
        access = {**access, "by_connector": grants_read}
    refused = {app_id for app_id, payload in zip(targets, results) if payload.get("notReady")}
    # The recount also reads connectors the page skipped (they ran out): one not ready there would count as 0 and carry an understated total.
    recount_refused = {app_id for app_id, payload in zip(recounted, counted) if payload.get("notReady")} if recount else set()
    if cursor is not None and (refused - left_out or recount_refused):
        # A connector this listing counted and has been listing stopped being ready: its rows past the boundary cannot be read, so the total carried from the first
        # page is no longer this listing's. The cursor is refused (the caller answers 400, as for any cursor that no longer applies) and the listing starts again,
        # counted afresh, with the connector named as not ready. Before the not-ready answer below: a caller retries that one with the same cursor.
        raise CursorError("a source of this listing is being prepared again; start the listing from its first page")
    if targets and len(refused) == len(targets):
        raise KnowledgeHubListingNotReady            # nothing to list at all: say so instead of an empty page
    left_out |= refused
    not_ready = [app_id for app_id in connectors if app_id in left_out]

    # A connector that stopped looking before it had a page (a bound on its scan) says where it got to (``resume``). Its rows are complete up to there and nothing is known past it, so the
    # page holds no row beyond the nearest such position: the next page starts there, and a page with no rows still has somewhere to go.
    stalled = resume_boundary(results, descending=descending, reverse=direction == "prev")
    if stalled is not None:
        kept = [[r for r in p["rows"] if not _past(r, stalled, descending=descending, reverse=direction == "prev")] for p in results]
        results = [{**p, "rows": k, "hasMore": bool(p["hasMore"] or p.get("resume") or len(k) < len(p["rows"]))} for p, k in zip(results, kept, strict=True)]

    merged = merge_pages(
        [
            PartitionFeed(
                partition_id=_connector_key(app_id),
                partition_kind="CONNECTOR",
                # A previous page arrives in page order from each connector; the
                # reverse merge walks outwards from the boundary, so each feed
                # has to start at the row nearest it.
                rows=iter(list(reversed(payload["rows"])) if direction == "prev"
                          else payload["rows"]),
            )
            for app_id, payload in zip(targets, results)
        ],
        limit=limit + skip,
        descending=descending,
        reverse=direction == "prev",
    )
    placed = min(skip, len(merged.rows))
    shown = merged.rows[placed:]

    # One batch check names the parents of the rows this page returns.
    await provider.name_knowledge_hub_parents(shown, org_id, access, user_key=user_key)

    more_beyond = any(
        payload["hasMore"] or _connector_key(app_id) not in merged.exhausted
        for app_id, payload in zip(targets, results)
    )
    live = {
        _connector_key(app_id)
        for app_id, payload in zip(targets, results)
        if not payload.get("notReady") and (payload["hasMore"] or _connector_key(app_id) not in merged.exhausted)
    }

    if reuse_total:
        total, counts, total_capped, counted_at = cursor.total, cursor.counts_by_type, cursor.total_capped, cursor.counted_at_ms
    else:
        counted_at = int(time.time() * 1000)
        total = sum(payload.get("total") or 0 for payload in counted)
        total_capped = any(payload.get("totalCapped") for payload in counted)
        counts_counter: Counter[str] = Counter()
        for payload in counted:
            counts_counter.update(payload.get("counts") or {})
        counts = dict(counts_counter)

    seen_before = 0
    if cursor is not None:
        seen_before = (
            cursor.items_seen if direction == "next"
            else max(0, cursor.items_seen - len(merged.rows))
        )
    seen_before += placed

    def issue(
        boundary: Boundary,
        next_direction: str,
        items_seen: int,
        live_set: set[str] | None,
    ) -> str:
        return encode(
            KnowledgeHubCursor(
                boundary=boundary,
                live=LivePartitions.of(keys, live_set) if live_set is not None else None,
                direction=next_direction,
                items_seen=items_seen,
                total=total,
                total_capped=total_capped,
                counts_by_type=counts,
                filters=filters,
                sort_by=sort_field,
                sort_order=sort_dir,
                mode="search",
                user_id=user_id,
                org_id=org_id,
                limit_apps=limit_apps,
                not_ready=sorted(left_out),
                counted_at_ms=counted_at,
            ),
            secret,
        )

    has_next = more_beyond if direction == "next" else True
    has_prev = (cursor is not None or placed > 0) if direction == "next" else more_beyond
    total, total_capped = at_least_shown(total, seen_before + len(shown), capped=total_capped)
    # The page's own first row; with none shown, the last row passed over (where a page placed short of the rows asked to pass resumes).
    first = Boundary.of(shown[0]) if shown else merged.last

    next_cursor = prev_cursor = None
    if merged.rows or stalled is not None:
        if has_next:
            # A page reached by going back knows nothing about which connectors
            # still hold rows *ahead* of it, so it carries no live set and the
            # next page queries them all — correct, only less selective.
            next_cursor = issue(
                merged.last or Boundary.of(stalled), "next", seen_before + len(shown),
                live if direction == "next" else None,
            )
        if has_prev:
            # Going back never carries a live set: a connector that ran out
            # going forward can still hold rows behind the boundary.
            prev_cursor = issue(first or Boundary.of(stalled), "prev", seen_before, None)

    # No live set: which connectors hold rows past a row passed over is not known, so a page read from here asks them all.
    placed_cursor = issue(Boundary.of(merged.rows[placed - 1]), "next", seen_before, None) if skip and placed == skip else None

    return SearchPage(
        rows=shown,
        total=total,
        counts_by_type=counts,
        start_index=seen_before + 1 if shown else 0,
        end_index=seen_before + len(shown),
        next_cursor=next_cursor,
        prev_cursor=prev_cursor,
        total_capped=total_capped,
        not_ready=not_ready,
        scan_cursor=(next_cursor if direction == "next" else prev_cursor) if not shown and stalled is not None else None,
        skipped=placed,
        placed_cursor=placed_cursor,
        # No live set, as for ``placed_cursor``: a page read from here asks every connector.
        cursor_after=lambda count: issue(Boundary.of(shown[count - 1]), "next", seen_before + count, None),
    )


def at_least_shown(total: int, shown: int, *, capped: bool) -> tuple[int, bool]:
    """A total below the rows a listing has shown so far (a capped count asks the access check about a bounded number of candidates, so it can admit
    fewer than a page that read on) is raised to them, as a lower bound; any other total is kept. Not exact at a walk's last page either: a provider
    can end a page with rows it did not ask about, so the rows shown are not proof of the whole."""
    return (shown, True) if total < shown else (total, capped)


def resume_boundary(results: list[dict[str, Any]], *, descending: bool, reverse: bool) -> dict[str, Any] | None:
    """The nearest position a connector stopped scanning at, or None when every connector gave all it had asked for."""
    stops = [p["resume"] for p in results if p.get("resume")]
    if not stops:
        return None
    keyed = [(key_for(s, descending=descending), s) for s in stops]
    return (max if reverse else min)(keyed, key=lambda k: k[0])[1]


def _past(row: dict[str, Any], stop: dict[str, Any], *, descending: bool, reverse: bool) -> bool:
    """Whether the row lies beyond the stop in the direction of the page."""
    a, b = key_for(row, descending=descending), key_for(stop, descending=descending)
    return a < b if reverse else b < a


def _targets(
    connectors: list[str],
    keys: list[str],
    cursor: KnowledgeHubCursor | None,
) -> list[str]:
    """The connectors this page queries.

    Everything, unless the cursor names a live subset that still lines up with
    the list this request just built. Nothing here narrows by filter: the
    filters already run inside each query, and a connector skipped by a wrong
    guess drops rows silently rather than failing.
    """
    if cursor is None or cursor.live is None:
        return list(connectors)
    selected = cursor.live.select(keys)
    if selected is None:
        return list(connectors)
    live = set(selected)
    return [
        app_id for app_id, key in zip(connectors, keys) if key in live
    ]


async def _run(
    provider: IGraphDBProvider,
    targets: list[str],
    *,
    org_id: str,
    access: dict[str, Any],
    limit: int,
    sort_field: str,
    sort_dir: str,
    filters: dict[str, Any],
    after: dict[str, Any] | None,
    direction: str,
    include_total: bool,
    max_concurrency: int | None,
    user_key: str | None = None,
    grants_read: dict[str, list[str]] | None = None,
    max_depth: int = 50,
    exact_total: bool = False,
) -> list[dict[str, Any]]:
    """One page per connector. Any failure aborts the page. With ``grants_read``
    each page reads its connector's grants itself and leaves them there."""
    gate = _gate(max_concurrency)
    granted = access.get("by_connector") or {}
    # Every connector's grants, or the user to read them: the walk from one App can pass through a node of another, whose grant counts.
    own_grants = ({"user_key": user_key, "grants_by_connector": granted} if grants_read is None
                  else {"user_key": user_key, "grants_out": grants_read})
    exact = {"exact_total": True} if exact_total and include_total else {}
    turn = exact_turn if exact else _shared_turn

    async def run(app_id: str) -> dict[str, Any]:
        async def call() -> dict[str, Any]:
            return await provider.get_knowledge_hub_connector_page_v3(
                app_id=app_id,
                org_id=org_id,
                grantee_ids=access["grantee_ids"],
                gated_app_ids=access["gated_app_ids"],
                granted_ids=None if grants_read is not None else granted[app_id],
                limit=limit,
                flatten=True,
                sort_field=sort_field,
                sort_dir=sort_dir,
                after=after,
                direction=direction,
                filters=filters,
                include_total=include_total,
                # Named once for the merged page, not once per connector.
                name_parents=False,
                max_depth=max_depth,
                **own_grants, **exact,
            )

        try:
            if gate is None:
                async with turn():
                    return await call()
            async with gate, turn():
                return await call()
        except KnowledgeHubListingNotReady:
            return {"rows": [], "hasMore": False, "total": 0, "counts": {}, "notReady": True}

    # A TaskGroup cancels its siblings when one raises, so a failed connector
    # does not leave the rest querying for a page nobody will return.
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(run(app_id)) for app_id in targets]
    except ExceptionGroup as failures:
        # A connector too large to list (or busy) fails the page as itself, not as a group nobody maps to a message.
        # The types, not a test function: Python 3.12 takes only a plain Python function here and refuses a compiled one (Cython).
        refused = failures.subgroup((KnowledgeHubListingTooLarge, KnowledgeHubListingBusy, KnowledgeHubListingNotReady))
        if refused is not None:
            raise refused.exceptions[0] from None
        raise
    return [task.result() for task in tasks]


def _gate(max_concurrency: int | None) -> asyncio.Semaphore | None:
    """A cap, or None when every call should run at once."""
    if max_concurrency is None or max_concurrency <= 0:
        return None
    return asyncio.Semaphore(max_concurrency)


def _shared_turn() -> AbstractAsyncContextManager[None]:
    """A turn under ``SHARED_MAX_CONCURRENCY``."""
    return _turn(_shared_gates, SHARED_MAX_CONCURRENCY)


def exact_turn() -> AbstractAsyncContextManager[None]:
    """A turn under ``EXACT_MAX_CONCURRENCY``, for a page asked for an exact total."""
    return _turn(_exact_gates, EXACT_MAX_CONCURRENCY)


@asynccontextmanager
async def _turn(gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore], most: int) -> AsyncIterator[None]:
    """One of the ``most`` turns of ``gates`` (0: no limit), or busy at the request's deadline."""
    if most <= 0:
        yield
        return
    loop = asyncio.get_running_loop()
    shared = gates.get(loop)
    if shared is None:
        shared = gates[loop] = asyncio.Semaphore(most)
    try:
        await asyncio.wait_for(shared.acquire(), seconds_left())
    except TimeoutError:
        raise KnowledgeHubListingBusy(timed_out=True) from None
    try:
        yield
    finally:
        shared.release()
