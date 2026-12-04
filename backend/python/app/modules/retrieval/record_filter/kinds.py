"""Record filter kinds: each one clause of a search's record-level filter. Today only people; types, dates and tags
plug in later as kinds of their own.

A kind gives the engine three reads. The engine never looks inside a kind, so a new kind is one class (plus the
store reads and indexes it needs); ``README.md`` in this folder is the guide and the contract.
  - ``estimate``: a bounded count of the org's records it matches. It may count records the reader cannot read: it
    only picks which kind drives the search (time), never an outcome.
  - ``pages``: the org's records it may match, inside the search's connectors, in pages behind an opaque cursor (each
    store keys it as its indexes allow). A page may hold records the reader cannot read and records ``matching`` then
    rejects; it must leave none out.
  - ``matching``: the predicate on each of a bounded list of records, each read alone (its own fields and edges, and
    the record groups and connector above it), never decided by another copy of the same content nor by a record
    above it: a folder that is a record has its own permissions, and a value on a hidden one would make a readable
    child match only where that folder exists.

A kind holds no caps, refusals or messages: those are the engine's, decided on readable matches only.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, Protocol

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection, Sequence

    from app.services.graph_db.common.record_filter_spec import (
        PeopleSpec,
        RecordFilterSpec,
    )
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


class RecordFilterKind(Protocol):
    name: ClassVar[str]
    # Ties of the estimate go to the lower rank.
    rank: ClassVar[int]

    async def estimate(self, graph: IGraphDBProvider, org_id: str, connectors: Collection[str], *, ceiling: int) -> int: ...

    def pages(self, graph: IGraphDBProvider, org_id: str, connectors: Collection[str], *, size: int) -> AsyncIterator[list[tuple[str, str]]]: ...

    async def matching(self, graph: IGraphDBProvider, org_id: str, record_ids: Sequence[str]) -> set[str]: ...


class _StoreKind:
    """A kind whose estimate and pages are the store's own reads of its spec."""

    name: ClassVar[str] = ""
    rank: ClassVar[int] = 0

    def __init__(self, spec: RecordFilterSpec) -> None:
        self.spec = spec

    async def estimate(self, graph: IGraphDBProvider, org_id: str, connectors: Collection[str], *, ceiling: int) -> int:
        return await graph.record_filter_estimate(org_id, self.spec, connector_ids=sorted(connectors), ceiling=ceiling)

    async def pages(
        self, graph: IGraphDBProvider, org_id: str, connectors: Collection[str], *, size: int,
    ) -> AsyncIterator[list[tuple[str, str]]]:
        cursor: object = None
        ids = sorted(connectors)
        while True:
            page, cursor = await graph.record_filter_page(org_id, self.spec, connector_ids=ids, after=cursor, limit=size)
            if page:
                yield page
            if cursor is None:
                return

    async def matching(self, graph: IGraphDBProvider, org_id: str, record_ids: Sequence[str]) -> set[str]:
        return await graph.record_filter_matching(org_id, self.spec, list(record_ids))

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.spec!r})"


class PeopleKind(_StoreKind):
    """A people clause: the record holds one of the clause's roles to one of its people."""

    name = "people"
    rank = 0

    def __init__(self, spec: PeopleSpec) -> None:
        super().__init__(spec)


# Every product kind. The contract test runs over this tuple, so a kind added here is tested without more wiring.
RECORD_FILTER_KINDS: tuple[type, ...] = (PeopleKind,)

__all__ = ["RECORD_FILTER_KINDS", "PeopleKind", "RecordFilterKind"]
