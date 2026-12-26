"""A membership-style record filter kind, for tests only: it proves a new kind plugs into the record-filter engine
(``app.modules.retrieval.record_filter``) through the kind interface alone, with no change to the engine.

Its shape is the one a label or collection filter has: values sit on nodes (a connector, a record group, a record) and a
record is a member when it or any node above it (a record group, then the connector; never a record) carries one of
the asked values; several values match any (OR within the kind); the engine ANDs it with every other kind.

Its membership data lives in the test (``Membership``), not in the store: candidates are every record under a node that
carries a value (hidden records included, as a store's index would list them), and ``matching`` reads each record's own
chain. Readability, connectors, copies, dates and refusals stay the engine's.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection, Mapping, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


@dataclass
class Membership:
    """``chain[record] = (record id, record group id, connector id)``; ``values[node] = the values it carries``;
    ``vrid[record]`` and ``org[record]`` as the store holds them."""

    chain: dict[str, tuple[str, ...]] = field(default_factory=dict)
    values: dict[str, set[str]] = field(default_factory=dict)
    vrid: dict[str, str] = field(default_factory=dict)
    org: dict[str, str] = field(default_factory=dict)

    def member(self, record_id: str, wanted: Collection[str]) -> bool:
        return any(self.values.get(node, set()) & set(wanted) for node in self.chain.get(record_id, ()))


class MembershipKind:
    """Records under a node carrying any of ``wanted``. ``reads`` counts what the kind read (for the bench)."""

    name: ClassVar[str] = "membership"
    rank: ClassVar[int] = 1

    def __init__(self, membership: Membership, wanted: Sequence[str], *, org_of: Mapping[str, str] | None = None) -> None:
        self.data = membership
        self.wanted = tuple(sorted(set(wanted)))
        # The store's org id for a world org (PostgreSQL suites rename orgs).
        self._org_of = dict(org_of or {})
        self.reads = 0

    def _candidates(self, org_id: str) -> list[str]:
        world_org = next((w for w, s in self._org_of.items() if s == org_id), org_id)
        return sorted(r for r in self.data.chain if self.data.org.get(r) == world_org and self.data.member(r, self.wanted))

    async def estimate(self, graph: IGraphDBProvider, org_id: str, connectors: Collection[str], *, ceiling: int) -> int:
        return min(ceiling, len(self._candidates(org_id)))

    async def pages(
        self, graph: IGraphDBProvider, org_id: str, connectors: Collection[str], *, size: int,
    ) -> AsyncIterator[list[tuple[str, str]]]:
        # A keyset on record id, as a store index would serve it: each page starts past the last id of the one before.
        ids = self._candidates(org_id)
        after = ""
        while True:
            start = bisect.bisect_right(ids, after)
            page = ids[start:start + size]
            if not page:
                return
            self.reads += len(page)
            yield [(r, self.data.vrid[r]) for r in page]
            after = page[-1]

    async def matching(self, graph: IGraphDBProvider, org_id: str, record_ids: Sequence[str]) -> set[str]:
        self.reads += len(record_ids)
        return {r for r in record_ids if self.data.member(r, self.wanted)}

    def __repr__(self) -> str:
        return f"MembershipKind({self.wanted!r})"


__all__ = ["Membership", "MembershipKind"]
