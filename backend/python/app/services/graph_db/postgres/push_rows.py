"""``PushRows`` on PostgreSQL (``services/graph_db/push_rows.py`` says what each method does)."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.postgres.ingest_rows import _in_tx, _same_org, _scope
from app.services.graph_db.push_rows import HeldGrant, PersonNode, WaitingRow

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from app.connectors.sources.custom_source.model import Entity
    from app.core.db import Tx
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

_ENTITY = {
    CollectionNames.RECORDS.value: "item",
    CollectionNames.RECORD_GROUPS.value: "container",
    CollectionNames.GROUPS.value: "group",
}
_WAITING = "SELECT org_id, connector_id, entry_id, entity, address, ready FROM ingest.ingest_waiting"
_READ_WAITING = f"""/* pipeshub:ingest.read_waiting */ {_WAITING}
    WHERE org_id = $1 AND connector_id = $2 AND entry_id = ANY($3::text[]) ORDER BY entry_id, address"""
_PERSON = """SELECT id, doc->>'userId' AS account_id, doc->>'email' AS address, doc->>'pushOpenFor' AS open_for, doc->>'pushCheck' AS "check",
    doc->>'pushOwnerAccount' AS owner_account, doc->>'pushOwnerLife' AS owner_life,
    ARRAY(SELECT jsonb_array_elements_text(CASE WHEN jsonb_typeof(doc->'pushAddresses') = 'array' THEN doc->'pushAddresses' ELSE '[]' END)) AS addresses,
    coalesce(doc->>'pushOwnerAccount', '') = '' AND EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = nodes.org_id
        AND e.coll = 'permission' AND e.from_coll = 'users' AND e.from_id = nodes.id AND e.doc->>'pushAddress' IS NOT NULL) AS leftover
    FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND doc->>'orgId' = $1"""


def _person(r: Any) -> PersonNode:  # noqa: ANN401
    return PersonNode(
        r["id"], r["account_id"] or "", r["address"] or "", r["open_for"] or "", r["check"] or "",
        (r["owner_account"] or "", r["owner_life"] or ""), tuple(r["addresses"]),
        r["leftover"],
    )


class PostgresPushRows:
    def __init__(self, provider: PostgresGraphProvider) -> None:
        self._provider = provider

    async def _in(self, tx: str, fn: Callable[[Tx], Awaitable[Any]]) -> Any:  # noqa: ANN401
        return await _in_tx(self._provider, tx, fn)

    async def _read(self, sql: str, *args: object, tx: str | None = None) -> list[Any]:
        return await self._provider._q(lambda t: t.fetch(sql, *args), tx)

    async def save_waiting(self, tx: str, org_id: str, rows: Sequence[WaitingRow]) -> None:
        _same_org(org_id, rows)
        rows = sorted({r.id: r for r in rows}.values(), key=lambda r: (r.entry_id, r.address))
        await self._in(tx, lambda t: t.execute("""/* pipeshub:ingest.save_waiting */ INSERT INTO ingest.ingest_waiting AS w (org_id, connector_id, entry_id, entity, address, ready)
            SELECT $1, r.* FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], $6::boolean[]) AS r
            ON CONFLICT (org_id, entry_id, address) DO UPDATE SET ready = excluded.ready WHERE w.connector_id = excluded.connector_id""",
            org_id, *([getattr(r, f) for r in rows] for f in ("connector_id", "entry_id", "entity", "address", "ready"))))

    async def read_waiting(self, tx: str, org_id: str, connector_id: str, entry_ids: Sequence[str]) -> list[WaitingRow]:
        org = _scope(org_id, connector_id)
        rows = await self._in(tx, lambda t: t.fetch(_READ_WAITING, org, connector_id, list(entry_ids)))
        return [WaitingRow(**dict(r)) for r in rows]

    async def delete_waiting(
        self, tx: str, org_id: str, connector_id: str, entry_ids: Sequence[str], addresses: Sequence[str] | None = None,
    ) -> int:
        org = _scope(org_id, connector_id)
        return await self._in(tx, lambda t: t.fetchval("""/* pipeshub:ingest.delete_waiting */ WITH d AS (DELETE FROM ingest.ingest_waiting
            WHERE org_id = $1 AND connector_id = $2 AND entry_id = ANY($3::text[]) AND ($4::text[] IS NULL OR address = ANY($4::text[])) RETURNING 1)
            SELECT count(*) FROM d""", org, connector_id, list(entry_ids), None if addresses is None else list(addresses)))

    async def waiting_addresses(self, org_id: str, after: str, limit: int) -> list[str]:
        rows = await self._read("""/* pipeshub:ingest.waiting_addresses */ SELECT DISTINCT address FROM ingest.ingest_waiting
            WHERE org_id = $1 AND NOT ready AND address > $2 ORDER BY address LIMIT $3""", _scope(org_id), after, limit)
        return [r["address"] for r in rows]

    async def page_waiting(self, org_id: str, address: str, after: str, limit: int) -> list[WaitingRow]:
        rows = await self._read(f"""/* pipeshub:ingest.page_waiting */ {_WAITING}
            WHERE org_id = $1 AND NOT ready AND address = $2 AND entry_id > $3 ORDER BY entry_id LIMIT $4""", _scope(org_id), address, after, limit)
        return [WaitingRow(**dict(r)) for r in rows]

    async def page_held(self, org_id: str, connector_id: str, after: str, limit: int) -> list[str]:
        rows = await self._read("""/* pipeshub:ingest.page_held */ SELECT DISTINCT address FROM ingest.ingest_waiting
            WHERE org_id = $1 AND connector_id = $2 AND NOT ready AND address > $3 ORDER BY address LIMIT $4""",
            _scope(org_id, connector_id), connector_id, after, limit)
        return [r["address"] for r in rows]

    async def holds(self, org_id: str, connector_id: str, address: str) -> bool:
        return bool(await self._read("""/* pipeshub:ingest.holds */ SELECT 1 AS x FROM ingest.ingest_waiting
            WHERE org_id = $1 AND connector_id = $2 AND NOT ready AND address = $3 LIMIT 1""",
            _scope(org_id, connector_id), connector_id, address))

    async def count_ready(self, org_id: str, connector_id: str) -> int:
        rows = await self._read("/* pipeshub:ingest.count_ready */ SELECT count(DISTINCT entry_id) AS n FROM ingest.ingest_waiting WHERE org_id = $1 AND connector_id = $2 AND ready",
                                _scope(org_id, connector_id), connector_id)
        return rows[0]["n"]

    async def page_ready(self, org_id: str, connector_id: str, after: str, limit: int) -> list[tuple[str, Entity]]:
        rows = await self._read("""/* pipeshub:ingest.page_ready */ SELECT DISTINCT entry_id, entity FROM ingest.ingest_waiting
            WHERE org_id = $1 AND connector_id = $2 AND ready AND entry_id > $3 ORDER BY entry_id LIMIT $4""", _scope(org_id, connector_id), connector_id, after, limit)
        return [(r["entry_id"], r["entity"]) for r in rows]

    async def persons(self, org_id: str, account_ids: Sequence[str], tx: str | None = None) -> list[PersonNode]:
        rows = await self._read(f"/* pipeshub:graph.push_persons */ {_PERSON} AND doc->>'userId' = ANY($2::text[]) ORDER BY id",
                                _scope(org_id), [a for a in account_ids if a], tx=tx)
        return [_person(r) for r in rows]

    async def page_unsettled(self, org_id: str, after: str, limit: int) -> list[PersonNode]:
        rows = await self._read(f"""/* pipeshub:graph.push_unsettled */ {_PERSON} AND coalesce(doc->>'userId', '') <> '' AND id > $2
            AND (doc->>'pushOpenFor' IS DISTINCT FROM doc->>'userId' OR coalesce(doc->>'pushCheck', '') <> ''
              OR (jsonb_typeof(doc->'pushAddresses') = 'array' AND (doc->'pushAddresses') - lower(coalesce(doc->>'email', '')) <> '[]'::jsonb))
            ORDER BY id LIMIT $3""", _scope(org_id), after, limit)
        return [_person(r) for r in rows]

    async def page_open(self, org_id: str, after: str, limit: int) -> list[PersonNode]:
        rows = await self._read(f"""/* pipeshub:graph.push_open */ {_PERSON} AND coalesce(doc->>'userId', '') <> '' AND id > $2
            AND doc->>'pushOpenFor' = doc->>'userId' ORDER BY id LIMIT $3""", _scope(org_id), after, limit)
        return [_person(r) for r in rows]

    async def holders_of(self, org_id: str, addresses: Sequence[str]) -> list[PersonNode]:
        rows = await self._read(f"/* pipeshub:graph.push_holders */ {_PERSON} AND doc->'pushAddresses' ?| $2::text[] ORDER BY id", _scope(org_id), list(addresses))
        return [_person(r) for r in rows]

    async def page_pens(self, org_id: str, after: str, limit: int) -> list[tuple[str, str]]:
        rows = await self._read("""/* pipeshub:graph.push_pens */ SELECT id, doc->>'pushAddress' AS address FROM graph.nodes WHERE org_id = $1 AND coll = 'person'
            AND doc->>'pushAddress' IS NOT NULL AND doc->>'email' IS NULL AND id > $2 ORDER BY id LIMIT $3""", _scope(org_id), after, limit)
        return [(r["id"], r["address"]) for r in rows]

    async def page_grants(
        self, org_id: str, collection: str, node_id: str, after: str, limit: int, *, address: str | None = None,
        entry_ids: Sequence[str] | None = None, tx: str | None = None,
    ) -> list[HeldGrant]:
        rows = await self._read("""/* pipeshub:graph.push_grants */ SELECT e.to_coll, e.to_id, e.doc->>'pushAddress' AS address, n.doc->>'connectorId' AS connector_id
            FROM graph.edges e JOIN graph.nodes n ON n.org_id = e.org_id AND n.coll = e.to_coll AND n.id = e.to_id
            WHERE e.org_id = $1 AND e.coll = 'permission' AND e.from_coll = $2 AND e.from_id = $3 AND e.to_id > $4 AND e.to_coll = ANY($8::text[])
              AND e.doc->>'pushAddress' IS NOT NULL AND ($6::text IS NULL OR e.doc->>'pushAddress' = $6) AND ($7::text[] IS NULL OR e.to_id = ANY($7::text[]))
            ORDER BY e.to_id LIMIT $5""", _scope(org_id), collection, node_id, after, limit, address,
            None if entry_ids is None else list(entry_ids), list(_ENTITY), tx=tx)
        return [HeldGrant(r["connector_id"], _ENTITY[r["to_coll"]], r["to_id"], r["address"]) for r in rows]
