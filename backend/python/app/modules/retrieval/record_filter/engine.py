"""The record-filter engine: the virtual records a search under record-level filters may read, found filter first.

The enumeration this replaces read every record the reader can open and checked all of them, so its cost grew with
the reader's whole readable set. Here the most selective kind drives:

1. Each kind estimates how many of the org's records it matches (it may count hidden ones: this only picks the driver).
2. The driver lists the candidate virtual record ids. The kind with the smallest estimate drives, paging its candidates
   inside the search's connectors in a keyset on record id. When every kind's estimate reaches the ceiling, the reader
   drives instead: their readable records in those connectors, read by a walk that stops past the same ceiling
   (``record_filter_readable``); a walk past it leaves the kind driving. Both feed the same decision below.
3. The copies of each new candidate's virtual record id that pass the enumeration's own conditions (live, indexed,
   not a placeholder, metadata filters, the search's dates) are read in ``(vrid, id)`` pages of ``page_size``; those
   in the search's connectors (a Collection's uploads only) that every kind admits (AND across kinds; a kind ORs its
   own values) are checked for the reader in batches of at most ``page_size`` nodes, ``node_ids_in_scope`` minus
   placeholders.
4. A virtual record id is decided by the smallest of those copies the reader may read, or is out.
5. Past ``k`` readable matches the search is too broad (``_over_k``, the one switch point); at the deadline it stops
   with the generic timed-out error, never a partial answer.

The engine is the only way a search under people is answered. Where the store's record-filter indexes are not ready
(a kind cannot page), the reader drives with no ceiling: the walk is the enumeration, inside the engine, under the same
decision. A search on a caller's behalf is bounded by the caller's own enumerated copies (``caller_copies``) and by the
caller's own access check on each copy (``caller_key``): a copy decides only when both may read it.

The set of matches M is a function of readable copies alone: deleting every record the reader cannot read leaves M
and every decider unchanged, and every stop rule reads M only. So the answer equals the deleted world's.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors, OriginTypes
from app.core.org_context import spawn_in_request
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.record_filter import budget
from app.services.graph_db.interface.graph_db_provider import (
    CONTAINER_SCOPE_FILTER_KEYS,
    STRICT_SCOPE_FILTER_KEY,
    requested_scope_ids,
)
from app.utils.request_deadline import seconds_left

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Collection,
        Mapping,
        Sequence,
    )

    from app.modules.retrieval.record_filter.kinds import RecordFilterKind
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


class RecordFilterTooBroad(Exception):
    """More than ``k`` virtual records the reader may read match: the search refuses instead of answering a part."""


class RecordFilterTimedOut(Exception):
    """The deadline passed before the matches were complete: the search answers the generic timed-out error."""


@dataclass(frozen=True)
class EngineInput:
    org_id: str
    user_key: str
    kinds: Sequence[RecordFilterKind]
    # The connectors whose records the search reads (scope, selection's apps, gated apps, the demo exclusion).
    connectors: frozenset[str]
    metadata_filters: Mapping[str, list[str]]
    # The search's source-date bounds: part of the enumeration's own conditions on a copy, as on the record-id path.
    time_range: Mapping[str, Any] | None = None
    scopes: Sequence[Any] = ()
    requested_connector_ids: frozenset[str] | None = None
    # Collections: the enumeration reads only their uploads.
    upload_only: frozenset[str] = frozenset()
    # The reader's userId, the search's graph filters and the excluded apps: what the reader driver's walk reads with
    # (``IGraphDBProvider.record_filter_readable``). Without a userId only a kind drives.
    user_id: str = ""
    filters: Mapping[str, Any] = field(default_factory=dict)
    excluded: frozenset[str] = frozenset()
    # False where the store's record-filter indexes are not built yet: no kind can page, so the reader's walk drives,
    # with no ceiling.
    indexes_ready: bool = True
    # A search on a caller's behalf: the record ids of the copies the caller may read. A copy outside it never decides.
    # None: no caller bound.
    caller_copies: frozenset[str] | None = None
    # A search on a caller's behalf: the caller's graph key, whose access check every copy the reader passed must pass
    # too (an enumeration can list a page its access check denies). "": the caller has no graph user, so no copy
    # decides. None: no caller.
    caller_key: str | None = None


_UPLOAD_ORIGIN = OriginTypes.UPLOAD.value

# The walk's ceiling where no kind can page: past any real store, so the walk is always complete.
_UNBOUNDED_WALK = 10**12

# Past a route's own deadline: the route's guard stops the search first and answers its timed-out error, so the
# engine never races it with an answer of its own.
_ROUTE_DEADLINE_SLACK_SECONDS = 2.0


class Deadline:
    """One search's record-filter deadline: the reads that build the engine's input and the run itself share it."""

    def __init__(self) -> None:
        left = seconds_left()
        budget_left = budget.default_deadline_seconds() if left is None else max(0.0, left) + _ROUTE_DEADLINE_SLACK_SECONDS
        self._end = time.monotonic() + budget_left

    def left(self) -> float:
        return self._end - time.monotonic()

    def check(self) -> None:
        if self.left() <= 0:
            raise RecordFilterTimedOut()

    async def within(self, aw: Any) -> Any:  # noqa: ANN401
        """``aw``'s result, or ``RecordFilterTimedOut`` once the deadline passes (``aw`` is cancelled)."""
        left = self.left()
        if left <= 0:
            if asyncio.iscoroutine(aw):
                aw.close()
            raise RecordFilterTimedOut()
        try:
            return await asyncio.wait_for(aw, timeout=left)
        except TimeoutError as exc:
            if self.left() <= 0:
                raise RecordFilterTimedOut() from exc
            raise


def _over_k(matched: Mapping[str, str], k: int) -> None:
    """The one place the size of M decides an outcome. Today: refuse past ``k`` (decided on readable matches only)."""
    if len(matched) > k:
        raise RecordFilterTooBroad()


async def _estimates(graph: IGraphDBProvider, inp: EngineInput, ceiling: int) -> list[int]:
    return list(await asyncio.gather(*(
        kind.estimate(graph, inp.org_id, inp.connectors, ceiling=ceiling) for kind in inp.kinds
    )))


def _smallest(inp: EngineInput, counts: Sequence[int]) -> RecordFilterKind:
    ranked = sorted(zip(counts, (k.rank for k in inp.kinds), range(len(inp.kinds)), strict=True))
    return inp.kinds[ranked[0][2]]


async def choose_driver(graph: IGraphDBProvider, inp: EngineInput) -> RecordFilterKind:
    """The kind with the smallest bounded estimate; ties go to the lower ``rank``. With one kind, no estimate is read."""
    if len(inp.kinds) == 1:
        return inp.kinds[0]
    return _smallest(inp, await _estimates(graph, inp, budget.estimate_ceiling()))


async def _next_page(pages: Any) -> Any:  # noqa: ANN401
    """The next page of ``pages``, as a coroutine for a request-scoped task."""
    return await pages.__anext__()


async def _discard(head: asyncio.Future[Any], pages: Any) -> None:  # noqa: ANN401
    """Drop a prefetched first page and close its pages iterator (the reader drives instead, or the run failed)."""
    head.cancel()
    try:
        with contextlib.suppress(Exception):    # the dropped page's own failure: nothing reads it
            await head
    except asyncio.CancelledError:
        # The page's own cancel ends here; a cancel of this task (the caller's deadline) goes on.
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
    with contextlib.suppress(RuntimeError):
        await pages.aclose()


def _signature(inp: EngineInput) -> str:
    """What a decision depends on besides the vrid: a memo shared by several runs never reuses a decision made under
    another filter set (another kind, date, scope or connector set), for another org or for another reader (a decision
    names a record that reader may read)."""
    return repr((
        inp.org_id, inp.user_key, inp.user_id, sorted(inp.excluded),
        sorted(repr(k) for k in inp.kinds), sorted((k, sorted(v)) for k, v in inp.metadata_filters.items()),
        sorted((inp.time_range or {}).items()), sorted(inp.connectors), [repr(s) for s in inp.scopes],
        sorted(inp.requested_connector_ids) if inp.requested_connector_ids is not None else None,
        sorted(inp.upload_only), inp.indexes_ready,
        None if inp.caller_copies is None else sorted(inp.caller_copies), inp.caller_key,
    ))


Memo = OrderedDict[tuple[str, str], "str | None"]


class Engine:
    """One engine run. ``memo`` ((filter-set signature, vrid) -> decider or None) can be shared by the runs of one tool
    call; it is bounded (``budget.memo_max``) and an evicted entry is only decided again."""

    def __init__(self, graph: IGraphDBProvider, inp: EngineInput, *, memo: Memo | None = None,
                 deadline: Deadline | None = None) -> None:
        self.graph, self.inp = graph, inp
        self.memo: Memo = memo if memo is not None else OrderedDict()
        self.sig = _signature(inp)
        self.clock = deadline if deadline is not None else Deadline()
        self._access: dict[str, dict[str, Any] | None] = {}
        self.stats: dict[str, Any] = {"pages": 0, "candidates": 0, "copies": 0, "checked": 0, "driver": ""}

    async def run(self, *, stop_at_first: bool = False) -> dict[str, str]:
        """vrid -> decider of every match (at most ``k``). Raises ``RecordFilterTooBroad`` past ``k``,
        ``RecordFilterTimedOut`` at the deadline, ``PermissionVerificationUnavailableError`` when a read fails or the
        reader has no graph identity."""
        if not self.inp.user_key:
            raise PermissionVerificationUnavailableError()
        if not self.inp.kinds or not self.inp.connectors:
            return {}
        k = budget.k()
        size = budget.page_size()
        matched: dict[str, str] = {}
        async with contextlib.aclosing(self._candidates(size)) as candidates:
            async for vrids in candidates:
                self.clock.check()
                self.stats["pages"] += 1
                self.stats["candidates"] += len(vrids)
                fresh = [v for v in vrids if v not in matched and (self.sig, v) not in self.memo]
                for i in range(0, len(fresh), size):
                    decided = await self.decide(fresh[i:i + size])
                    matched.update({v: decider for v, decider in decided.items() if decider is not None})
                # A vrid decided by an earlier page (or an earlier run of this tool call) counts once.
                for v in vrids:
                    decider = self.memo.get((self.sig, v))
                    if decider is not None:
                        matched[v] = decider
                _over_k(matched, k)
                if stop_at_first and matched:
                    return matched
        return matched

    async def _candidates(self, size: int) -> AsyncIterator[list[str]]:
        """The driver's candidates, as sorted pages of virtual record ids. Either driver lists every vrid that a
        readable copy can decide (the kind: every record it may match; the reader: every record they may read), so the
        decision of ``decide`` over them, and so the answer, does not depend on which one drives."""
        walk, kind, prefetched = await self._choose(size)
        if walk is not None:
            self.stats["driver"] = "reader"
            for i in range(0, len(walk), size):
                yield walk[i:i + size]
            return
        self.stats["driver"] = "kind"
        if kind is None:
            return
        pages, head = prefetched or (kind.pages(self.graph, self.inp.org_id, self.inp.connectors, size=size), None)
        try:
            if head is not None:
                try:
                    first = await self._timed(head)
                except StopAsyncIteration:
                    return
                yield sorted({v for _, v in first if v})
            while True:
                # Each page read is under the deadline: one slow page must not hold the worker past it.
                try:
                    page = await self._timed(pages.__anext__())
                except StopAsyncIteration:
                    return
                yield sorted({v for _, v in page if v})
        finally:
            if head is not None and not head.done():
                await _discard(head, pages)
            else:
                with contextlib.suppress(RuntimeError):
                    await pages.aclose()

    async def _choose(
        self, size: int,
    ) -> tuple[list[str] | None, RecordFilterKind | None, tuple[Any, asyncio.Future[Any]] | None]:
        """(the reader's walk, or None) or (None, the driving kind, its pages with the first one already asked for).

        Chosen from the estimates only: the reader drives when every kind's estimate reaches the ceiling and the walk
        ends under it. With one kind its first page is read while its estimate is, so a selective kind pays no extra
        round trip for the choice."""
        if not self.inp.indexes_ready:
            # No kind can page: the walk drives whatever its size (as the enumeration did), and a reader without a
            # walk is an outage, never "no match".
            if not self.inp.user_id:
                raise PermissionVerificationUnavailableError()
            walk = await self._walk(_UNBOUNDED_WALK)
            if walk is None:
                raise PermissionVerificationUnavailableError()
            return walk, None, None
        mode = budget.driver_override()
        ceiling = budget.estimate_ceiling()
        if mode == "kind" or not self.inp.user_id:
            return None, await self._timed(choose_driver(self.graph, self.inp)), None
        if mode == "reader":
            walk = await self._walk(ceiling)
            return (walk, None, None) if walk is not None else (None, await self._timed(choose_driver(self.graph, self.inp)), None)
        if len(self.inp.kinds) == 1:
            kind = self.inp.kinds[0]
            pages = kind.pages(self.graph, self.inp.org_id, self.inp.connectors, size=size)
            head = spawn_in_request(_next_page(pages))
            try:
                count = await self._timed(kind.estimate(self.graph, self.inp.org_id, self.inp.connectors, ceiling=ceiling))
                walk = await self._walk(ceiling) if count >= ceiling else None
            except BaseException:
                await _discard(head, pages)
                raise
            if walk is not None:
                await _discard(head, pages)
                return walk, None, None
            return None, kind, (pages, head)
        counts = await self._timed(_estimates(self.graph, self.inp, ceiling))
        if min(counts) >= ceiling:
            walk = await self._walk(ceiling)
            if walk is not None:
                return walk, None, None
        return None, _smallest(self.inp, counts), None

    async def _walk(self, ceiling: int) -> list[str] | None:
        """The vrids of the records the reader may read in the search's connectors, or None past ``ceiling``."""
        vrids, complete = await self._timed(self.graph.record_filter_readable(
            self.inp.user_id, self.inp.org_id, connector_ids=sorted(self.inp.connectors),
            filters=dict(self.inp.filters), time_range=dict(self.inp.time_range) if self.inp.time_range else None,
            exclude_app_ids=self.inp.excluded, ceiling=ceiling,
        ))
        if not complete or len(vrids) > ceiling:
            self.stats["walk"] = None
            return None
        self.stats["walk"] = len(vrids)
        return sorted(set(vrids))

    async def decide(self, vrids: Sequence[str]) -> dict[str, str | None]:
        """vrid -> the smallest copy (by record id) that passes the enumeration's conditions, lies in the search's
        connectors, that every kind admits and that the reader may read; None when there is none. Copies are read and
        checked in pages of ``page_size``, so a vrid with thousands of copies never holds more than a page."""
        out: dict[str, str | None] = dict.fromkeys(vrids)
        wanted = set(out)
        size = budget.page_size()
        after: tuple[str, str] | None = None
        while wanted:
            rows = await self._timed(self.graph.get_vrid_copies(
                self.inp.org_id, sorted(wanted), metadata_filters=dict(self.inp.metadata_filters),
                time_range=dict(self.inp.time_range) if self.inp.time_range else None, after=after, limit=size,
            ))
            if not rows:
                break
            after = (rows[-1][1], rows[-1][0])
            page = [
                (v, rid, c) for rid, v, c, origin in rows
                if v in wanted and c in self.inp.connectors
                and (self.inp.caller_copies is None or rid in self.inp.caller_copies)
                and (c not in self.inp.upload_only or origin == _UPLOAD_ORIGIN)
                # A copy above the vrid's best so far cannot decide it.
                and (out[v] is None or rid < out[v])  # type: ignore[operator]
            ]
            keep = await admitted_by_kinds(
                self.graph, self.inp.org_id, self.inp.kinds, [rid for _, rid, _ in page], within=self._timed,
            )
            passing = [row for row in page if row[1] in keep]
            self.stats["copies"] += len(passing)
            readable = await self._readable(passing)
            for v, rid, _ in passing:
                if rid in readable and (out[v] is None or rid < out[v]):  # type: ignore[operator]
                    out[v] = rid
            if len(rows) < size:
                break
        for v, decider in out.items():
            self._remember(v, decider)
        return out

    async def _access_for(self, connector: str) -> dict[str, Any] | None:
        if connector not in self._access:
            self._access[connector] = await self._timed(
                self.graph.record_filter_access(self.inp.user_key, self.inp.org_id, connector))
        return self._access[connector]

    async def _readable(self, copies: Sequence[tuple[str, str, str]]) -> set[str]:
        """The copies the reader may read: ``node_ids_in_scope`` minus placeholders, checked per connector (one access
        context each) in batches of at most ``page_size`` node ids, ``budget.inflight`` at a time."""
        if not copies:
            return set()
        by_connector: dict[str, list[str]] = {}
        for _, rid, connector in copies:
            by_connector.setdefault(connector, []).append(rid)
        size = budget.page_size()
        slots = asyncio.Semaphore(budget.inflight())

        async def one(connector: str, batch: list[str]) -> frozenset[str]:
            async with slots:
                self.clock.check()
                access = await self._access_for(connector)
                check = await self._timed(self.graph.check_access(
                    self.inp.user_key, self.inp.org_id, node_ids=batch, indexed_only=True,
                    connector_ids=self.inp.requested_connector_ids, scopes=self.inp.scopes, access=access,
                ))
                self.stats["checked"] += len(batch)
                return (check.node_ids_in_scope - check.placeholder_ids) & frozenset(batch)

        found = await asyncio.gather(*(
            one(c, ids[i:i + size]) for c, ids in sorted(by_connector.items()) for i in range(0, len(ids), size)
        ))
        readable: set[str] = set().union(*found)
        if self.inp.caller_key is None or not readable:
            return readable
        if not self.inp.caller_key:
            return set()
        ordered = sorted(readable)

        async def caller(batch: list[str]) -> frozenset[str]:
            async with slots:
                self.clock.check()
                check = await self._timed(self.graph.check_access(
                    self.inp.caller_key, self.inp.org_id, node_ids=batch, indexed_only=True,
                ))
                return (check.node_ids - check.placeholder_ids) & frozenset(batch)

        kept = await asyncio.gather(*(caller(ordered[i:i + size]) for i in range(0, len(ordered), size)))
        return set().union(*kept)

    def _remember(self, vrid: str, decider: str | None) -> None:
        key = (self.sig, vrid)
        self.memo[key] = decider
        self.memo.move_to_end(key)
        while len(self.memo) > budget.memo_max():
            self.memo.popitem(last=False)

    async def _timed(self, aw: Any) -> Any:  # noqa: ANN401
        return await self.clock.within(aw)


async def admitted_by_kinds(
    graph: IGraphDBProvider, org_id: str, kinds: Sequence[RecordFilterKind], record_ids: Sequence[str],
    *, within: Callable[[Awaitable[set[str]]], Awaitable[set[str]]] | None = None,
) -> set[str]:
    """The ids of ``record_ids`` (records of ``org_id``) that every kind admits: AND across kinds, a kind ORs its own
    values, each record read alone (``RecordFilterKind.matching``). No access check. The engine decides its copies with
    it, and the knowledge tools a record the engine never lists (one not indexed yet), so the two cannot drift.
    ``within`` wraps each read (the engine's deadline). Raises the store's error when a read fails."""
    ids = list(dict.fromkeys(i for i in record_ids if i))
    for kind in kinds:
        if not ids:
            break
        read = kind.matching(graph, org_id, ids)
        admitted = await (within(read) if within is not None else read)
        ids = [i for i in ids if i in admitted]
    return set(ids)


def eligible_connectors(
    *, gated_apps: Sequence[Mapping[str, Any]], org_apps: Sequence[Mapping[str, Any]], scope: Collection[str] | None,
    strict: bool, excluded: Collection[str],
) -> frozenset[str]:
    """The connectors the enumeration would read for this search: the user's gated connectors without the excluded
    ones, plus the org's Collections (the access check decides each); unscoped, no hidden Collection; scoped, only
    what the scope names; strict with nothing selected, nothing."""
    kb_type = Connectors.KNOWLEDGE_BASE.value
    kbs = {str(a.get("_key") or a.get("id")): a for a in org_apps if (a.get("type") or "") == kb_type and (a.get("_key") or a.get("id"))}
    gated_kb = {str(a.get("_key") or a.get("id")) for a in gated_apps if (a.get("type") or "") == kb_type}
    connectors = {
        str(a.get("_key") or a.get("id")) for a in gated_apps
        if (a.get("_key") or a.get("id")) and (a.get("type") or "") != kb_type
    } - set(excluded) - gated_kb - set(kbs)
    if scope is None:
        if strict:
            return frozenset()
        return frozenset(connectors | {i for i, a in kbs.items() if not a.get("isHidden")})
    wanted = set(scope)
    return frozenset((connectors & wanted) | (set(kbs) & wanted))


async def engine_input(
    graph: IGraphDBProvider, *, org_id: str, user_key: str, kinds: Sequence[RecordFilterKind], filters: Mapping[str, Any],
    time_range: Mapping[str, Any] | None, scopes: Sequence[Any], excluded: Collection[str], user_id: str = "",
    indexes_ready: bool = True, caller_copies: Collection[str] | None = None, caller_key: str | None = None,
) -> EngineInput:
    """The engine's input for a search with these graph filters (``retrieval_service._graph_filters``): the connectors
    the enumeration would read for the reader, the metadata filters, the Collections (uploads only). Raises the store's
    error when the apps cannot be read (never read as "no connectors")."""
    gated, org_apps = await asyncio.gather(
        graph.get_gated_apps(user_key, org_id),
        graph.get_org_apps(org_id, active_only=False, raise_on_error=True),
    )
    scope = requested_scope_ids(filters)
    connectors = eligible_connectors(
        gated_apps=gated or [], org_apps=org_apps or [], scope=scope,
        strict=bool(filters.get(STRICT_SCOPE_FILTER_KEY)), excluded=excluded,
    )
    metadata = {k: v for k, v in filters.items() if k not in CONTAINER_SCOPE_FILTER_KEYS and k != STRICT_SCOPE_FILTER_KEY and v}
    kb_type = Connectors.KNOWLEDGE_BASE.value
    return EngineInput(
        org_id=org_id, user_key=user_key, kinds=list(kinds), connectors=connectors, metadata_filters=metadata,
        time_range=time_range, scopes=tuple(scopes), requested_connector_ids=frozenset(scope) if scope is not None else None,
        upload_only=frozenset(str(a.get("_key") or a.get("id")) for a in org_apps or []
                              if (a.get("type") or "") == kb_type and (a.get("_key") or a.get("id"))),
        user_id=user_id, filters=dict(filters), excluded=frozenset(excluded), indexes_ready=indexes_ready,
        caller_copies=None if caller_copies is None else frozenset(caller_copies), caller_key=caller_key,
    )


__all__ = [
    "Deadline", "Engine", "EngineInput", "RecordFilterTimedOut", "RecordFilterTooBroad", "admitted_by_kinds", "choose_driver",
    "eligible_connectors", "engine_input",
]
