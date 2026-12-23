"""What a source graph store gives the copy. One ``SourceGraphReader`` per store (``readers/``); everything else is shared."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.migrations.graph_to_pg.model import Row


class UnknownShape(RuntimeError):
    """The source holds a collection, label or relationship type the copy has no mapping for: the run stops (fail closed)."""


@dataclass(frozen=True)
class Stream:
    """One source collection (or label, or relationship type), read in key order."""
    kind: str                      # model.NODE or model.EDGE
    coll: str                      # the source's own name

    @property
    def name(self) -> str:
        return f"{self.kind}:{self.coll}"


@dataclass(frozen=True)
class Page:
    rows: list[Row]
    after: str | None              # the cursor of the next page; None: the stream is done


@dataclass(frozen=True)
class Problem:
    """A preflight finding that stops the copy. ``keys`` are row idents an accept-list may cover; a problem without keys cannot be accepted."""
    code: str
    detail: str
    keys: tuple[str, ...] = ()


class SourceGraphReader(Protocol):
    name: str

    async def streams(self) -> list[Stream]:
        """Every stream to copy; raises ``UnknownShape`` for anything unmapped."""
        ...

    async def page(self, stream: Stream, after: str | None, limit: int) -> Page:
        """Up to ``limit`` rows after the cursor, in the stream's key order, mapped to the PostgreSQL row shape."""
        ...

    async def count(self, stream: Stream) -> int:
        ...

    async def organizations(self) -> list[str]:
        """The keys of the source's organization nodes."""
        ...

    async def preflight(self, org: str) -> list[Problem]:
        """Rows that name an org other than ``org``, and rows the copy would collapse (two source rows, one PostgreSQL key)."""
        ...

    async def read_only(self) -> bool:
        """Whether the source refuses writes now. An offline copy is only a copy if nothing changes under it."""
        ...


class SourceKeyReader(Protocol):
    """Re-reads by key, for a copy that follows changes after the bulk."""

    async def nodes(self, coll: str, ids: Sequence[str]) -> list[Row]:
        ...

    async def edges_between(self, coll: str, from_coll: str, from_id: str, to_coll: str, to_id: str) -> list[Row]:
        ...
