"""What a source graph store gives the copy. One ``SourceGraphReader`` per store (``readers/``); everything else is shared."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from app.modules.record_index import projector

if TYPE_CHECKING:
    from app.migrations.graph_to_pg.model import Row


class UnknownShape(RuntimeError):
    """The source holds a collection, label or relationship type the copy has no mapping for: the run stops (fail closed)."""


def refuse_rows_not_copied(rows: dict[str, int], *, deletion_log: str) -> None:
    """Raises for a kind of row the copy does not carry and the source already holds: the records' resolved values, which only the
    record index projector writes, and the deletion log (``deletion_log`` names it) once that projector is on. The projector is the
    log's only reader. While it is off it has never read a row nor kept a watermark, so it starts from a full pass whenever it is
    turned on, and the rows every delete writes since ``attr_rev.ATTR_REV_WRITE`` went on are left out. shortcut: copy them before the
    projector is turned on."""
    if not projector.switched_on():
        rows = {name: n for name, n in rows.items() if name != deletion_log}
    if held := {name: n for name, n in rows.items() if n}:
        raise UnknownShape(f"rows the copy does not carry to the PostgreSQL graph: {held}")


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
    """A preflight finding that stops the copy. ``keys`` are accept-list entries (``model.entry``) that may cover it; a problem without keys
    cannot be accepted, nor can one with ``more`` rows than its keys name."""
    code: str
    detail: str
    keys: tuple[tuple[str, str, str], ...] = ()
    more: bool = False


def source_removal_left(rows: int) -> list[Problem]:
    """A removed custom source's rows name the files still to be deleted, and the copy leaves these rows out."""
    return [Problem("custom_source_removal", f"{rows} rows of custom sources are left: once a source is deleted the application removes them, and the files they name, "
                    "while it runs and the source takes writes; set read-only mode after that. If they stay, check that the file storage can be reached "
                    "and that the connector's removal has finished (customSourceRemoval in the log)")] if rows else []


class SourceGraphReader(Protocol):
    name: str

    async def streams(self) -> list[Stream]:
        """Every stream to copy; raises ``UnknownShape`` for anything unmapped."""
        ...

    async def page(self, stream: Stream, after: str | None, limit: int) -> Page:
        """Up to ``limit`` rows after the cursor, in the stream's key order, mapped to the PostgreSQL row shape."""
        ...

    async def organizations(self) -> list[str]:
        """The keys of the source's own organization nodes: not the external ones (an account a connector keeps as an organization,
        ``isExternal``), which are copied as any other node."""
        ...

    async def preflight(self, org: str) -> list[Problem]:
        """Rows that name an org other than ``org``, and rows the copy would collapse (two source rows, one PostgreSQL key)."""
        ...

    async def count(self, stream: Stream) -> int:
        """How many rows the stream holds, by the source's own count (not by paging). Verify compares it with the rows paging read, so a
        row paging never reaches is found."""
        ...

    async def read_only(self) -> bool:
        """Whether the source refuses writes now. An offline copy is only a copy if nothing changes under it."""
        ...

    async def uptime(self) -> float:
        """Seconds since the source server started. Read-only mode may not survive a restart, so a restart during the copy is found by an
        uptime shorter than the time since the copy started; raises when the server does not say."""
        ...
