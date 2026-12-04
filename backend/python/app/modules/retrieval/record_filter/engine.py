"""The record-filter engine: the virtual records a search under record-level filters may read, found filter first.

The enumeration this replaces read every record the reader can open and checked all of them, so its cost grew with
the reader's whole readable set. Here the most selective kind drives:

1. Each kind estimates how many of the org's records it matches (it may count hidden ones: this only picks the driver).
2. The driver pages its candidates inside the search's connectors, in a keyset on record id.
3. The copies of each new candidate's virtual record id that pass the enumeration's own conditions (live, indexed,
   not a placeholder, metadata filters, the search's dates) are read in ``(vrid, id)`` pages of ``page_size``; those
   in the search's connectors (a Collection's uploads only) that every kind admits (AND across kinds; a kind ORs its
   own values) are checked for the reader in batches of at most ``page_size`` nodes, ``node_ids_in_scope`` minus
   placeholders.
4. A virtual record id is decided by the smallest of those copies the reader may read, or is out.
5. Past ``k`` readable matches the search is too broad (``_over_k``, the one switch point); at the deadline it stops
   with the generic timed-out error, never a partial answer.

The set of matches M is a function of readable copies alone: deleting every record the reader cannot read leaves M
and every decider unchanged, and every stop rule reads M only. So the answer equals the deleted world's.
"""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors, OriginTypes
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.record_filter import budget
from app.services.graph_db.interface.graph_db_provider import (
    CONTAINER_SCOPE_FILTER_KEYS,
    STRICT_SCOPE_FILTER_KEY,
    requested_scope_ids,
)
from app.utils.request_deadline import seconds_left

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from app.modules.retrieval.record_filter.kinds import RecordFilterKind
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


class RecordFilterTooBroad(Exception):  # noqa: N818 - an outcome, not a fault
    """More than ``k`` virtual records the reader may read match: the search refuses instead of answering a part."""


class RecordFilterTimedOut(Exception):  # noqa: N818 - an outcome, not a fault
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


_UPLOAD_ORIGIN = OriginTypes.UPLOAD.value

# Past a route's own deadline: the route's guard stops the search first and answers its timed-out error, so the
# engine never races it with an answer of its own.
_ROUTE_DEADLINE_SLACK_SECONDS = 2.0


class _Clock:
    def __init__(self) -> None:
        left = seconds_left()
        budget_left = budget.default_deadline_seconds() if left is None else max(0.0, left) + _ROUTE_DEADLINE_SLACK_SECONDS
        self._end = time.monotonic() + budget_left

    def left(self) -> float:
        return self._end - time.monotonic()

    def check(self) -> None:
        if self.left() <= 0:
            raise RecordFilterTimedOut()


def _over_k(matched: Mapping[str, str], k: int) -> None:
    """The one place the size of M decides an outcome. Today: refuse past ``k`` (decided on readable matches only)."""
    if len(matched) > k:
        raise RecordFilterTooBroad()


async def choose_driver(graph: IGraphDBProvider, inp: EngineInput) -> RecordFilterKind:
    """The kind with the smallest bounded estimate; ties go to the lower ``rank``. With one kind, no estimate is read."""
    if len(inp.kinds) == 1:
        return inp.kinds[0]
    ceiling = budget.estimate_ceiling()
    counts = await asyncio.gather(*(
        kind.estimate(graph, inp.org_id, inp.connectors, ceiling=ceiling) for kind in inp.kinds
    ))
    ranked = sorted(zip(counts, (k.rank for k in inp.kinds), range(len(inp.kinds)), strict=True))
    return inp.kinds[ranked[0][2]]


def _signature(inp: EngineInput) -> str:
    """What a decision depends on besides the vrid: a memo shared by several runs never reuses a decision made under
    another filter set (another kind, date, scope or connector set)."""
    return repr((
        sorted(repr(k) for k in inp.kinds), sorted((k, sorted(v)) for k, v in inp.metadata_filters.items()),
        sorted((inp.time_range or {}).items()), sorted(inp.connectors), [repr(s) for s in inp.scopes],
        sorted(inp.requested_connector_ids) if inp.requested_connector_ids is not None else None,
        sorted(inp.upload_only),
    ))


Memo = OrderedDict[tuple[str, str], "str | None"]


class Engine:
    """One engine run. ``memo`` ((filter-set signature, vrid) -> decider or None) can be shared by the runs of one tool
    call; it is bounded (``budget.memo_max``) and an evicted entry is only decided again."""

    def __init__(self, graph: IGraphDBProvider, inp: EngineInput, *, memo: Memo | None = None) -> None:
        self.graph, self.inp = graph, inp
        self.memo: Memo = memo if memo is not None else OrderedDict()
        self.sig = _signature(inp)
        self.clock = _Clock()
        self._access: dict[str, dict[str, Any] | None] = {}
        self.stats = {"pages": 0, "candidates": 0, "copies": 0, "checked": 0}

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
        driver = await self._timed(choose_driver(self.graph, self.inp))
        matched: dict[str, str] = {}
        async for page in driver.pages(self.graph, self.inp.org_id, self.inp.connectors, size=size):
            self.clock.check()
            self.stats["pages"] += 1
            self.stats["candidates"] += len(page)
            vrids = sorted({v for _, v in page if v})
            fresh = [v for v in vrids if v not in matched and (self.sig, v) not in self.memo]
            for i in range(0, len(fresh), size):
                for v, decider in (await self.decide(fresh[i:i + size])).items():
                    if decider is not None:
                        matched[v] = decider
            # A vrid decided by an earlier page (or an earlier run of this tool call) counts once.
            for v in vrids:
                decider = self.memo.get((self.sig, v))
                if decider is not None:
                    matched[v] = decider
            _over_k(matched, k)
            if stop_at_first and matched:
                return matched
        return matched

    async def decide(self, vrids: Sequence[str]) -> dict[str, str | None]:
        """vrid -> the smallest copy (by record id) that passes the enumeration's conditions, lies in the search's
        connectors, that every kind admits and that the reader may read; None when there is none. Copies are read and
        checked in pages of ``page_size``, so a vrid with thousands of copies never holds more than a page."""
        out: dict[str, str | None] = {v: None for v in vrids}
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
                and (c not in self.inp.upload_only or origin == _UPLOAD_ORIGIN)
                # A copy above the vrid's best so far cannot decide it.
                and (out[v] is None or rid < out[v])  # type: ignore[operator]
            ]
            ids = [rid for _, rid, _ in page]
            for kind in self.inp.kinds:
                if not ids:
                    break
                admitted = await self._timed(kind.matching(self.graph, self.inp.org_id, ids))
                ids = [i for i in ids if i in admitted]
            keep = set(ids)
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
        return set().union(*found)

    def _remember(self, vrid: str, decider: str | None) -> None:
        key = (self.sig, vrid)
        self.memo[key] = decider
        self.memo.move_to_end(key)
        while len(self.memo) > budget.memo_max():
            self.memo.popitem(last=False)

    async def _timed(self, aw: Any) -> Any:  # noqa: ANN401
        left = self.clock.left()
        if left <= 0:
            if asyncio.iscoroutine(aw):
                aw.close()
            raise RecordFilterTimedOut()
        try:
            return await asyncio.wait_for(aw, timeout=left)
        except TimeoutError as exc:
            if self.clock.left() <= 0:
                raise RecordFilterTimedOut() from exc
            raise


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
    time_range: Mapping[str, Any] | None, scopes: Sequence[Any], excluded: Collection[str],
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
    )


__all__ = [
    "Engine", "EngineInput", "RecordFilterTimedOut", "RecordFilterTooBroad", "choose_driver", "eligible_connectors",
    "engine_input",
]
