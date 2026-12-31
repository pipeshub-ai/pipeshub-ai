"""What a custom source keeps for addresses nobody was given an entry for, and the reads its doors need.

A waiting row is one (entry, address): the source lists the address on the entry, and no grant exists for it, because
the account there is on hold, or the address was used before and nobody has it now. ``ready``: the person may have the
entry now, so the source is asked to send it again.

A person node carries grants of custom sources only for its owner (``pushOwnerAccount`` and ``pushOwnerLife``), and
``pushAddresses`` names every address it was given one for. A pen is a ``person`` node without ``email``: it holds the
grants for ``pushAddress``, an address nobody has or had, and nobody reads through it.

Every method filters by ``org_id``, on every store, and raises ``ValueError`` when it, or a named ``connector_id``, is
empty. ``tx`` is a transaction of the graph provider. A write that loses to another fails as ``IngestRows`` says. The
caller holds the entry's ledger row while it changes the entry's waiting rows.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.connectors.sources.custom_source.model import Entity

_ROW = uuid.UUID("5d0b0a5c-6d0e-4f0b-9d53-6a1b0a3f7c21")
_PEN = uuid.UUID("a1f6c1de-0b0c-4d0e-8a55-1f1f2f0b9e42")


@dataclass(frozen=True)
class WaitingRow:
    org_id: str
    connector_id: str
    entry_id: str
    entity: Entity
    address: str
    ready: bool = False

    @property
    def id(self) -> str:
        return str(uuid.uuid5(_ROW, f"{self.entry_id}\0{self.address}"))


@dataclass(frozen=True)
class HeldGrant:
    """A grant of a custom source on a person's node or a pen."""

    connector_id: str
    entity: Entity
    entry_id: str
    address: str


@dataclass(frozen=True)
class PersonNode:
    """What the doors read of a user node. The stored fields that are not set are empty here."""

    id: str
    account_id: str
    address: str
    open_for: str = ""
    check: str = ""
    owner: tuple[str, str] = ("", "")
    addresses: tuple[str, ...] = ()
    #: It has no owner and still carries grants: closing took the owner's name away. Nobody may use it before they are gone.
    leftover: bool = False

    @property
    def is_open(self) -> bool:
        return bool(self.account_id) and self.open_for == self.account_id


def pen_id(org_id: str, address: str) -> str:
    return str(uuid.uuid5(_PEN, f"{org_id}\0{address}"))


class PushRows(Protocol):
    async def save_waiting(self, tx: str, org_id: str, rows: Sequence[WaitingRow]) -> None:
        """Insert or replace. Raises ``ValueError`` for a row of another org."""
        ...

    async def read_waiting(
        self, tx: str, org_id: str, connector_id: str, entry_ids: Sequence[str]
    ) -> list[WaitingRow]: ...

    async def delete_waiting(
        self, tx: str, org_id: str, connector_id: str, entry_ids: Sequence[str], addresses: Sequence[str] | None = None
    ) -> int:
        """The rows of these entries: of ``addresses``, or with None all of them. Answers how many went."""
        ...

    async def waiting_addresses(self, org_id: str, after: str, limit: int) -> list[str]:
        """Addresses after ``after`` with a row that is not ready, in order, each once."""
        ...

    async def page_waiting(self, org_id: str, address: str, after: str, limit: int) -> list[WaitingRow]:
        """The rows of one address that are not ready and whose entry comes after ``after``, by entry."""
        ...

    async def page_held(self, org_id: str, connector_id: str, after: str, limit: int) -> list[str]:
        """Addresses after ``after`` for which the source has a row that is not ready, in order, each once."""
        ...

    async def holds(self, org_id: str, connector_id: str, address: str) -> bool:
        """Whether the source has a row of the address that is not ready."""
        ...

    async def count_ready(self, org_id: str, connector_id: str) -> int:
        """How many entries of the source have a ready row."""
        ...

    async def page_ready(self, org_id: str, connector_id: str, after: str, limit: int) -> list[tuple[str, Entity]]:
        """Those entries (id, entity) after ``after``, by id, each once. Never an address."""
        ...

    async def persons(self, org_id: str, account_ids: Sequence[str], tx: str | None = None) -> list[PersonNode]:
        """The user nodes that name one of these accounts now."""
        ...

    async def page_unsettled(self, org_id: str, after: str, limit: int) -> list[PersonNode]:
        """User nodes after ``after``, by id, that are not open, carry an unfinished attempt to open, or carry grants
        for an address that is not theirs now."""
        ...

    async def page_open(self, org_id: str, after: str, limit: int) -> list[PersonNode]:
        """User nodes after ``after``, by id, that are open."""
        ...

    async def holders_of(self, org_id: str, addresses: Sequence[str]) -> list[PersonNode]:
        """The user nodes whose ``pushAddresses`` name one of these."""
        ...

    async def page_pens(self, org_id: str, after: str, limit: int) -> list[tuple[str, str]]:
        """Pens (id, address) after ``after``, by id."""
        ...

    async def page_grants(
        self, org_id: str, collection: str, node_id: str, after: str, limit: int, *, address: str | None = None,
        entry_ids: Sequence[str] | None = None, tx: str | None = None
    ) -> list[HeldGrant]:
        """The custom sources' grants of one user node or pen whose entry comes after ``after``, by entry: all, for one
        address, or on these entries. Grants of other connectors are never answered."""
        ...


def push_rows_for(provider: object) -> PushRows:
    """The row store on this provider's graph store."""
    # imported here: each store imports this module, and a process loads only the provider it runs
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    if isinstance(provider, Neo4jProvider):
        from app.services.graph_db.neo4j.push_rows import Neo4jPushRows

        return Neo4jPushRows(provider)
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    if isinstance(provider, ArangoHTTPProvider):
        from app.services.graph_db.arango.push_rows import ArangoPushRows

        return ArangoPushRows(provider)
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    if isinstance(provider, PostgresGraphProvider):
        from app.services.graph_db.postgres.push_rows import PostgresPushRows

        return PostgresPushRows(provider)
    raise TypeError(f"no row store for {type(provider).__name__}")
