"""The rows a custom source keeps beside the graph, and the one interface each graph store implements for them.

A store locks, reads, saves, pages and counts. It decides nothing: versions, access, deletes and holds are
``custom_source/rules.py``'s. ``tests/integration/graph_db/ingest_rows_contract.py`` holds every store to what is
said here.

Every method filters by ``org_id`` and, where it takes one, ``connector_id``, on every store, and raises
``ValueError`` when either is empty (``connector_id=None``, where it is allowed, means every source). A row of another org or source is never returned, changed or counted, also
when its exact id is named. ``tx`` is a transaction of the graph provider (``begin_transaction``); a store whose
provider cannot open an explicit one (``opens_explicit_transaction``) raises ``ExplicitTransactionsRequired``
instead of writing outside one.

A write that loses to another transaction either waits for it or fails with an error the provider knows as a write
conflict (``is_write_conflict``); the caller rolls back and runs the whole transaction again.

One transaction takes its locks in this order: ledger rows (all of them in one ``lock_rows``, which locks by id),
the source's open session, then the source (``touch_source``). No ledger row or session is locked after
``touch_source``; whatever must be judged under the source's lock is read with ``read_rows`` or ``open_deletes``,
which lock nothing. After it come the writes: the rows already claimed, and the uploads of their items
(``move_upload`` to ``kept`` or ``removing``). The one exception is opening a session: when ``lock_session`` found
none, it is asked again after ``touch_source``, which is where two openers take turns.

Where a thing is: its ledger row holds the current ``container`` and ``parent`` (the caller's ids; ``parent`` names a
row of the row's own entity), written in the same transaction as the graph links. While ``pending_container`` or
``pending_parent`` is set, the pending pair is its place and the current one is not read.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Generic, Literal, Protocol, TypeVar

from app.config.constants.arangodb import CollectionNames

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.connectors.sources.custom_source.model import (
        Entity,
        LedgerRow,
        SourceState,
    )

RowT = TypeVar("RowT")

# What ``page_due`` lists: rows with ``state`` "deleting"; with a ``list_job``; with a pending place
# (``pending_container`` or ``pending_parent``); with a ``retry_at`` that has passed.
Due = Literal["deleting", "list_job", "move", "retry"]

UploadState = Literal["waiting", "ready", "kept", "removing"]

# What ``touch_source`` may add to: the source's totals, and its two removal counters.
TOTALS = ("items", "containers", "groups", "undefined")
DELTAS = (*TOTALS, "removing_lists", "removals_left", "round")

# Where the rows are kept on the graph stores that hold them as documents, in the order ledger, details, sessions,
# uploads, waiting rows (``push_rows.py``). A row's document id is its ledger id, session id or upload id, and every document carries orgId and
# connectorId, which is how an org's erase finds it.
INGEST_COLLECTIONS = tuple(c.value for c in (
    CollectionNames.INGEST_LEDGER, CollectionNames.INGEST_DETAILS,
    CollectionNames.INGEST_SESSIONS, CollectionNames.INGEST_UPLOADS, CollectionNames.INGEST_WAITING,
))


class ExplicitTransactionsRequired(RuntimeError):
    """The graph store commits each statement on its own, so the rows cannot be written safely."""


@dataclass(frozen=True)
class RowKey:
    """A ledger row to claim: its internal id, and what to insert when there is none."""

    id: str
    entity: Entity
    external_id: str


@dataclass(frozen=True)
class Page(Generic[RowT]):
    """``next`` is passed back as ``after``; None when there is nothing more."""

    rows: tuple[RowT, ...] = ()
    next: str | None = None


@dataclass(frozen=True)
class DetailsRow:
    """What rarely changes and can be long, under the same id as the ledger row."""

    org_id: str
    connector_id: str
    id: str
    attributes: Mapping | None = None
    facts: Mapping | None = None


@dataclass(frozen=True)
class UploadRow:
    """One stored or awaited file. ``owner_id`` is the ledger id it is for."""

    org_id: str
    connector_id: str
    upload_id: str
    owner_id: str
    state: UploadState
    created_at: int
    updated_at: int
    document_id: str | None = None
    file_name: str | None = None
    size: int | None = None
    sha256: str | None = None
    list_count: int | None = None
    link_until: int | None = None


@dataclass(frozen=True)
class SessionRow:
    """One full sync."""

    org_id: str
    connector_id: str
    session_id: str
    sync_id: str
    state: Literal["open", "completed", "aborted"]
    round: int
    created_at: int
    counts: Mapping = field(default_factory=dict)
    hold_id: str | None = None
    expires_at: int | None = None


class IngestRows(Protocol):
    async def lock_rows(
        self, tx: str, org_id: str, connector_id: str, keys: Sequence[RowKey]
    ) -> dict[str, LedgerRow]:
        """For each key: insert an ``undefined`` row if there is none, lock it, read it. Locks are taken in id
        order, whatever order the keys come in. Answers by id; a key whose id another source holds is left out.

        A row that another transaction deletes while this one waits for it is inserted afresh, or the call fails
        with a write conflict; it is never answered as it was, nor read as held elsewhere."""
        ...

    async def read_rows(
        self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]
    ) -> dict[str, LedgerRow]:
        """The rows there are, by id, as committed or written by ``tx``. Locks nothing and inserts nothing."""
        ...

    async def delete_rows(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]) -> int:
        """Delete these ledger rows and their details, and answer how many ledger rows went. The caller holds them
        (``lock_rows``) and has checked that they may go."""
        ...

    async def save_rows(self, tx: str, org_id: str, rows: Sequence[LedgerRow]) -> None:
        """Replace whole rows claimed by ``lock_rows``. Never creates one. Raises ``ValueError`` for a row of
        another org, and ``LookupError`` when a row is not there; the transaction is then rolled back."""
        ...

    async def mark_unresolved(
        self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], reason: str
    ) -> int:
        """Set ``access_state`` to "unresolved" and ``last_error`` to ``reason`` on those of the source's rows there
        are, and answer how many. Every other field stays, so the rows need no ``lock_rows``. Never creates one."""
        ...

    async def touch_source(
        self, tx: str, org_id: str, connector_id: str, deltas: Mapping[str, int]
    ) -> SourceState | None:
        """Raise ``ingestSeq`` on the source's app document, add ``deltas`` (keys of ``DELTAS``; "round" is the
        source's ``ingestRound``) and answer the document as it is afterwards; None when the org has no such app, and then nothing is written. The update
        locks the document until the transaction ends, so it takes turns with every other write of it, a delete
        mark included. It never raises the structure generation."""
        ...

    async def read_details(
        self, tx: str, org_id: str, connector_id: str, ids: Sequence[str]
    ) -> dict[str, DetailsRow]: ...

    async def save_details(self, tx: str, org_id: str, rows: Sequence[DetailsRow]) -> None:
        """Insert or replace. Raises ``ValueError`` for a row of another org, and never changes the row of another
        org or source that holds the same id."""
        ...

    async def page(
        self, org_id: str, connector_id: str, entity: Entity, after: str | None, limit: int
    ) -> Page[LedgerRow]:
        """One source's rows of one entity in every state, by id. A row there throughout the walk is returned
        exactly once, whatever is added or removed meanwhile."""
        ...

    async def page_problems(self, org_id: str, connector_id: str, after: str | None, limit: int) -> Page[LedgerRow]:
        """One source's live and undefined rows that have a ``problem`` or an unresolved access list, of every
        entity, by id. Reads only those rows."""
        ...

    async def page_due(
        self, org_id: str, what: Due, now_ms: int, after: str | None, limit: int, connector_id: str | None = None
    ) -> Page[LedgerRow]:
        """The org's unfinished rows of one kind, or one source's, longest waiting first (``retry_at`` for "retry", else
        ``updated_at``; then id). ``after`` is opaque, so rows that cannot be finished do not hide the ones behind
        them. Reads only unfinished rows."""
        ...

    async def open_deletes(self, tx: str, org_id: str, connector_id: str, limit: int) -> list[LedgerRow]:
        """Up to ``limit`` of the source's ``deleting`` rows, as ``tx`` sees them. Locks nothing."""
        ...

    async def old_texts(self, tx: str, org_id: str, connector_id: str, limit: int) -> list[LedgerRow]:
        """Up to ``limit`` of the source's rows with ``old_text``, as ``tx`` sees them. Locks nothing, and reads no
        other row."""
        ...

    async def page_expired(self, org_id: str, now_ms: int, after: str | None, limit: int) -> Page[LedgerRow]:
        """The org's rows whose ``expires_at`` is at or before ``now_ms``, oldest first; a row with ``retry_at``
        still owes something and is left out. ``after`` is opaque."""
        ...

    async def add_uploads(self, tx: str, org_id: str, rows: Sequence[UploadRow]) -> None:
        """Insert. Raises ``ValueError`` for a row of another org, and never changes a row that is there."""
        ...

    async def delete_uploads(self, tx: str, org_id: str, connector_id: str, upload_ids: Sequence[str]) -> int:
        """Delete those of these uploads that are ``removing``, and answer how many went."""
        ...

    async def read_uploads(
        self, tx: str, org_id: str, connector_id: str, upload_ids: Sequence[str]
    ) -> dict[str, UploadRow]: ...

    async def source_uploads(
        self, tx: str, org_id: str, connector_id: str, after: str | None, limit: int
    ) -> list[UploadRow]:
        """One source's uploads in every state, by upload id, those after ``after``."""
        ...

    async def upload_totals(self, org_id: str, connector_id: str | None) -> tuple[int, int]:
        """How many uploads are neither ``kept`` nor ``removing``, and their declared bytes (``size``, unset is 0):
        of one source, or with None of the whole org. Reads only such rows."""
        ...

    async def page_unfinished_uploads(self, org_id: str, updated_before_ms: int, limit: int) -> list[UploadRow]:
        """The org's uploads in any state but ``kept`` that have not changed since, oldest first. Reads no
        ``kept`` row."""
        ...

    async def move_upload(
        self, tx: str, org_id: str, connector_id: str, upload_id: str, expect: UploadState, to: UploadState, /,
        **fields: object
    ) -> bool:
        """Set the state, and ``fields`` of ``UploadRow`` (not an id, the owner
        included, nor the org or the source), if the state is
        still ``expect``. False, with nothing written, when it is not or the source has no such upload."""
        ...

    async def list_sessions(self, tx: str, org_id: str, connector_id: str) -> list[SessionRow]:
        """Every kept session of the source, in any state. A caller that changes one holds the source's lock."""
        ...

    async def lock_session(self, tx: str, org_id: str, connector_id: str) -> SessionRow | None:
        """Lock and read the source's open session; None when none is open."""
        ...

    async def save_session(self, tx: str, org_id: str, row: SessionRow) -> None:
        """Insert or replace. Raises ``ValueError`` for a row of another org, and never changes the row of another
        org or source that holds the same id."""
        ...

    async def page_expired_sessions(
        self, org_id: str, now_ms: int, after: str | None, limit: int
    ) -> Page[SessionRow]:
        """The org's sessions, in any state, whose ``expires_at`` is at or before ``now_ms``, oldest first.
        ``after`` is opaque."""
        ...

    async def delete_sessions(self, tx: str, org_id: str, session_ids: Sequence[str], now_ms: int) -> int:
        """Delete those of these sessions that are not ``open`` and expired at ``now_ms``; answer how many went."""
        ...

    async def source_uses_all(self, tx: str, org_id: str, connector_id: str) -> bool:
        """Whether a row of the source, not ``deleted`` or ``swept``, has ``combine`` or ``pending_combine``
        "all"."""
        ...

    async def children(
        self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], after: str | None, limit: int
    ) -> Page[LedgerRow]:
        """The ``live`` and ``deleting`` rows directly under any of ``ids``, by id, each once.

        By the ledger alone (see "Where a thing is" above): under a container are the rows whose ``container`` is
        it and the containers whose ``parent`` is it; under an item, the items whose ``parent`` is it."""
        ...

    async def count_below(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], cap: int) -> int:
        """How many rows ``children`` finds at any depth under ``ids``, ``ids`` not counted; stops at ``cap``."""
        ...

    async def depth_below(self, tx: str, org_id: str, connector_id: str, ids: Sequence[str], cap: int) -> int:
        """How many levels ``children`` finds under ``ids``, 0 when nothing is under them; stops at ``cap``. It
        walks the whole subtree, so ask it only of one that ``count_below`` found to be small."""
        ...

    async def ancestors(self, tx: str, org_id: str, connector_id: str, id: str, cap: int) -> list[LedgerRow]:  # noqa: A002
        """The rows above ``id``, nearest first, in any state: the ``parent`` of each, pending one first. Stops at
        ``cap``, so a loop shows ``id`` in the answer."""
        ...

    async def delete_source_page(self, org_id: str, connector_id: str, limit: int) -> int:
        """Delete up to ``limit`` rows of one source from all four tables, and answer how many went; 0 when none
        is left. The caller has removed the files the upload rows name."""
        ...


def ingest_rows_for(provider: object) -> IngestRows:
    """The row store on this provider's graph store."""
    # imported here: each store imports this module, and a process loads only the provider it runs
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    if isinstance(provider, Neo4jProvider):
        from app.services.graph_db.neo4j.ingest_rows import Neo4jIngestRows

        return Neo4jIngestRows(provider)
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    if isinstance(provider, ArangoHTTPProvider):
        from app.services.graph_db.arango.ingest_rows import ArangoIngestRows

        return ArangoIngestRows(provider)
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    if isinstance(provider, PostgresGraphProvider):
        from app.services.graph_db.postgres.ingest_rows import PostgresIngestRows

        return PostgresIngestRows(provider)
    raise TypeError(f"no row store for {type(provider).__name__}")
