"""The two ports of graph write capture, used while a running install copies its graph (ArangoDB or Neo4j) into PostgreSQL.

Write side, in every process that writes the graph: before a write, the keys it is about to change are recorded (``GraphCapture.record``),
and the record is settled once the write's source transaction has ended (``settle``). Read side, for the copy only: ``ChangeFeed`` hands
out the settled changes; the copy never reads the capture tables itself.

A change names what to re-read from the source, never a payload. ``op`` is one of:

- ``N`` a node (``coll``, ``key``); absent from the source, it is deleted as for ``D``
- ``D`` a node deleted, with every edge that touches it
- ``E`` the edges of node ``key`` in ``edge_coll``, in ``direction`` (``o`` out, ``i`` in, ``b`` both)
- ``P`` the edges ``coll/key -> to_coll/to_key`` in ``edge_coll``
- ``F`` every node of ``coll`` whose ``field`` equals ``key``
- ``C`` the whole collection ``coll`` (``*`` for every collection)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, NamedTuple, Protocol

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

Op = Literal["N", "D", "E", "P", "F", "C"]
Outcome = Literal["done", "unknown"]
MarkerReason = Literal["org_unresolved", "bypass", "ddl"]


class Intent(NamedTuple):
    op: Op
    coll: str
    key: str | None = None
    edge_coll: str = ""
    direction: Literal["o", "i", "b", "-"] = "-"
    to_coll: str = ""
    to_key: str = ""
    field: str = ""


@dataclass(frozen=True)
class Control:
    """The one row that switches capture: ``state`` is ``off``, ``planned``, ``armed`` or ``retired``."""

    epoch: int
    state: str


class GraphCaptureUnavailable(RuntimeError):
    """A graph write was refused because its keys could not be recorded, or this process cannot tell whether it must record them.
    Nothing was written; the write can be tried again."""


class UncapturedGraphWrite(RuntimeError):
    """A write that capture could not account for (strict mode only: tests and the capture check in CI)."""


class ControlSource(Protocol):
    async def read(self) -> Control: ...


class CaptureSink(Protocol):
    """Appends to the capture log. Each call returns the positions it was given (one shared sequence for intents and markers)."""

    async def intents(self, org_id: str, intents: Sequence[Intent]) -> list[int]: ...

    async def markers(self, collections: Sequence[str], reason: MarkerReason) -> list[int]: ...


class Ticket(Protocol):
    txn: str | None


class GraphCapture(Protocol):
    async def record(self, org_id: str | None, intents: Sequence[Intent], txn: str | None) -> Ticket: ...

    def settle(self, ticket: Ticket, outcome: Outcome) -> None: ...


Point = tuple[int, int]  # (txid, seq): where a change sits in the feed


class Change(NamedTuple):
    txid: int
    seq: int
    org_id: str | None  # None for a marker
    intent: Intent


@dataclass(frozen=True)
class BarrierReport:
    epoch: int
    armed: list[str]
    blocking: list[str]  # processes not armed at the epoch, stale ones included


@dataclass(frozen=True)
class Lag:
    pending: int
    first_seq: int | None
    last_seq: int | None
    markers: int


class ChangeFeed(Protocol):
    """What the copy reads, in ``(txid, seq)`` order. A change is handed out only once its source write can no longer be running and every
    change before it in that order has been handed out, so a cursor never passes one that commits later. It may come more than once."""

    async def start_point(self) -> Point: ...  # read before the first bulk page

    async def read(self, after: Point, limit: int) -> list[Change]: ...

    async def ack(self, point: Point) -> None: ...  # durable and monotonic; deletes nothing

    async def acked(self) -> Point: ...  # where a restarted copy goes on from

    def keys_since(self, point: Point) -> AsyncIterator[Change]: ...  # acked changes included, for the final verification

    async def armed(self, epoch: int) -> BarrierReport: ...

    async def markers(self, since: Point) -> list[Change]: ...

    async def lag(self) -> Lag: ...

    def fenced(self) -> None: ...  # after a probed source fence every recorded change counts as settled
