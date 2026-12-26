"""Link keys on PostgreSQL: the statements that link records of different connectors the same whatever order they are saved in.

Key nodes are ``linkKeys`` nodes, each holder's state a ``linkStates`` node (id: the record's id), and the
``REFERS_TO`` / ``LIVES_AT`` / ``LIVED_AT`` edges ``linkRefs`` edges told apart by ``doc.kind``: a reference is keyed
by its relation and part, a record's place at a key by ``at`` (a soft delete changes its kind in place). A
``LINKED_TO`` edge derived from them is a ``nodeRelations`` edge with ``matchedBy``.

Every method is one unit of work (the caller's transaction, or one of its own at READ COMMITTED). A materialise takes
the holders' state rows ``FOR UPDATE`` in id order in a statement of its own, so every statement after it reads what
was committed before the lock was granted.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import TYPE_CHECKING

from app.core.org_context import system
from app.services.graph_db.common.link_marks import (
    LINK_BACKFILL_HOLDER_URLS,
    OwedLinkHolder,
    OwedLinkKey,
    note_tokened_keys,
)
from app.services.graph_db.postgres.base import _doc, _j
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.core.db.uow import Tx

_ADDRESS_MATCHED = ["url", "key"]
# The vetted owed reads answer at most this many rows a call.
MAX_OWED_PAGE = 10_000

# A backfill or catch-up page; $1 is the org, $4 ``LINK_BACKFILL_HOLDER_URLS``. Statements are literal text (no formatting,
# no joins), so the pages repeat the row and its holder: test_link_page_statements pins that they agree.
_BACKFILL_PAGE = """/* pipeshub:graph.link_backfill_page */ SELECT r.id, r.doc->>'webUrl' AS "webUrl",
                r.doc->>'recordType' AS "recordType", (r.doc->>'isDependentNode')::boolean AS "isDependentNode",
                (r.doc->>'isPlaceholder')::boolean AS "isPlaceholder", (r.doc->>'isDeleted')::boolean AS "isDeleted",
                r.doc->>'linkKeysDigest' AS "linkKeysDigest", r.doc->>'linkRefsDigest' AS "linkRefsDigest",
                h.id AS "holderId", h.doc->>'linkRefsDigest' AS "holderRefsDigest",
                CASE WHEN h.id IS NOT NULL AND (h.doc->>'linkRefsDigest') IS NULL THEN ARRAY(
                    SELECT l.doc->>'webUrl' FROM graph.edges c
                    JOIN graph.nodes l ON l.org_id = $1 AND l.coll = 'records' AND l.id = c.to_id
                    WHERE c.org_id = $1 AND c.coll = 'nodeRelations' AND c.from_coll = 'records' AND c.from_id = h.id
                      AND c.to_coll = 'records' AND c.doc->>'relationshipType' = 'PARENT_CHILD'
                      AND l.doc->>'recordType' = 'LINK' AND (l.doc->>'webUrl') IS NOT NULL
                      AND (coalesce(l.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb
                           OR (h.doc->'isDeleted' = 'true'::jsonb AND (l.doc->>'deleteBatchId') IS NOT NULL
                               AND l.doc->>'deleteBatchId' = h.doc->>'deleteBatchId'))
                    ORDER BY l.id LIMIT $4) END AS "holderUrls"
            FROM graph.nodes r LEFT JOIN LATERAL (SELECT hn.id, hn.doc FROM graph.edges p
                JOIN graph.nodes hn ON hn.org_id = $1 AND hn.coll = 'records' AND hn.id = p.from_id
                WHERE r.doc->>'recordType' = 'LINK' AND p.org_id = $1 AND p.coll = 'nodeRelations' AND p.to_coll = 'records'
                  AND p.to_id = r.id AND p.from_coll = 'records' AND p.doc->>'relationshipType' = 'PARENT_CHILD'
                ORDER BY hn.id LIMIT 1) h ON true
            WHERE r.org_id = $1 AND r.coll = 'records' AND ($2::text IS NULL OR r.id > $2) ORDER BY r.id LIMIT $3"""
_CATCH_UP_PAGE = """/* pipeshub:graph.link_catchup_page */ SELECT r.id, r.doc->>'webUrl' AS "webUrl",
                r.doc->>'recordType' AS "recordType", (r.doc->>'isDependentNode')::boolean AS "isDependentNode",
                (r.doc->>'isPlaceholder')::boolean AS "isPlaceholder", (r.doc->>'isDeleted')::boolean AS "isDeleted",
                r.doc->>'linkKeysDigest' AS "linkKeysDigest", r.doc->>'linkRefsDigest' AS "linkRefsDigest",
                h.id AS "holderId", h.doc->>'linkRefsDigest' AS "holderRefsDigest",
                CASE WHEN h.id IS NOT NULL AND (h.doc->>'linkRefsDigest') IS NULL THEN ARRAY(
                    SELECT l.doc->>'webUrl' FROM graph.edges c
                    JOIN graph.nodes l ON l.org_id = $1 AND l.coll = 'records' AND l.id = c.to_id
                    WHERE c.org_id = $1 AND c.coll = 'nodeRelations' AND c.from_coll = 'records' AND c.from_id = h.id
                      AND c.to_coll = 'records' AND c.doc->>'relationshipType' = 'PARENT_CHILD'
                      AND l.doc->>'recordType' = 'LINK' AND (l.doc->>'webUrl') IS NOT NULL
                      AND (coalesce(l.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb
                           OR (h.doc->'isDeleted' = 'true'::jsonb AND (l.doc->>'deleteBatchId') IS NOT NULL
                               AND l.doc->>'deleteBatchId' = h.doc->>'deleteBatchId'))
                    ORDER BY l.id LIMIT $4) END AS "holderUrls",
                w.written_at::numeric AS "updatedAtTimestamp"
            FROM graph.records_written_since($2, $3, $5, $6) w JOIN graph.nodes r ON r.org_id = $1 AND r.coll = 'records' AND r.id = w.node_id
            LEFT JOIN LATERAL (SELECT hn.id, hn.doc FROM graph.edges p
                JOIN graph.nodes hn ON hn.org_id = $1 AND hn.coll = 'records' AND hn.id = p.from_id
                WHERE r.doc->>'recordType' = 'LINK' AND p.org_id = $1 AND p.coll = 'nodeRelations' AND p.to_coll = 'records'
                  AND p.to_id = r.id AND p.from_coll = 'records' AND p.doc->>'relationshipType' = 'PARENT_CHILD'
                ORDER BY hn.id LIMIT 1) h ON true
            ORDER BY w.written_at, w.node_id COLLATE ucs_basic"""
# The same page for a cursor id, connector id or limit the vetted read refuses: it reads every record of the organisation.
_CATCH_UP_PAGE_LONG = """/* pipeshub:graph.link_catchup_page_long */ SELECT r.id, r.doc->>'webUrl' AS "webUrl",
                r.doc->>'recordType' AS "recordType", (r.doc->>'isDependentNode')::boolean AS "isDependentNode",
                (r.doc->>'isPlaceholder')::boolean AS "isPlaceholder", (r.doc->>'isDeleted')::boolean AS "isDeleted",
                r.doc->>'linkKeysDigest' AS "linkKeysDigest", r.doc->>'linkRefsDigest' AS "linkRefsDigest",
                h.id AS "holderId", h.doc->>'linkRefsDigest' AS "holderRefsDigest",
                CASE WHEN h.id IS NOT NULL AND (h.doc->>'linkRefsDigest') IS NULL THEN ARRAY(
                    SELECT l.doc->>'webUrl' FROM graph.edges c
                    JOIN graph.nodes l ON l.org_id = $1 AND l.coll = 'records' AND l.id = c.to_id
                    WHERE c.org_id = $1 AND c.coll = 'nodeRelations' AND c.from_coll = 'records' AND c.from_id = h.id
                      AND c.to_coll = 'records' AND c.doc->>'relationshipType' = 'PARENT_CHILD'
                      AND l.doc->>'recordType' = 'LINK' AND (l.doc->>'webUrl') IS NOT NULL
                      AND (coalesce(l.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb
                           OR (h.doc->'isDeleted' = 'true'::jsonb AND (l.doc->>'deleteBatchId') IS NOT NULL
                               AND l.doc->>'deleteBatchId' = h.doc->>'deleteBatchId'))
                    ORDER BY l.id LIMIT $4) END AS "holderUrls",
                (r.doc->'updatedAtTimestamp')::numeric AS "updatedAtTimestamp"
            FROM graph.nodes r LEFT JOIN LATERAL (SELECT hn.id, hn.doc FROM graph.edges p
                JOIN graph.nodes hn ON hn.org_id = $1 AND hn.coll = 'records' AND hn.id = p.from_id
                WHERE r.doc->>'recordType' = 'LINK' AND p.org_id = $1 AND p.coll = 'nodeRelations' AND p.to_coll = 'records'
                  AND p.to_id = r.id AND p.from_coll = 'records' AND p.doc->>'relationshipType' = 'PARENT_CHILD'
                ORDER BY hn.id LIMIT 1) h ON true
            WHERE r.org_id = $1 AND r.coll = 'records' AND r.doc->>'connectorId' = $2
              AND jsonb_typeof(r.doc->'updatedAtTimestamp') = 'number'
              AND (r.doc->'updatedAtTimestamp', r.id COLLATE ucs_basic) > (to_jsonb($3::numeric), $5::text COLLATE ucs_basic)
            ORDER BY r.doc->>'connectorId', r.doc->'updatedAtTimestamp', r.id COLLATE ucs_basic LIMIT $6"""


def _number(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


def _ref_ekey(relation: str, part: str) -> str:
    return f"REFERS_TO\x1f{relation}\x1f{part}"


def link_mark_params() -> tuple[str, int]:
    return uuid.uuid4().hex, get_epoch_timestamp_in_ms()


async def _move_eligibility(tx: Tx, org_id: str, record_ids: list[str], *, live: bool, token: str, now: int) -> list[str]:
    """The key edges of ``record_ids`` moved for a soft delete (``live`` false) or a restore, and a token on each key
    whose ``LIVES_AT`` changed: statements an eligibility writer runs in its own unit, after its write. Returns the
    keys given a token."""
    if not record_ids:
        return []
    if live:
        # A restore moves a key edge back only for a record that is a link target again.
        keys = await tx.fetch("""/* pipeshub:graph.link_restore_eligibility */ UPDATE graph.edges e
            SET doc = e.doc || jsonb_build_object('kind', 'LIVES_AT')
            WHERE e.org_id = $1 AND e.coll = 'linkRefs' AND e.from_coll = 'records' AND e.from_id = ANY($2::text[])
              AND e.ekey = 'at' AND e.doc->>'kind' = 'LIVED_AT'
              AND EXISTS (SELECT 1 FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = e.from_id AND (coalesce(r.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb AND coalesce(r.doc->'isPlaceholder', 'false'::jsonb) <> 'true'::jsonb AND coalesce(r.doc->>'recordType', '') <> 'LINK'))
            RETURNING e.to_id""", org_id, sorted(set(record_ids)))
    else:
        keys = await tx.fetch("""/* pipeshub:graph.link_trash_eligibility */ UPDATE graph.edges e
            SET doc = e.doc || jsonb_build_object('kind', 'LIVED_AT')
            WHERE e.org_id = $1 AND e.coll = 'linkRefs' AND e.from_coll = 'records' AND e.from_id = ANY($2::text[])
              AND e.ekey = 'at' AND e.doc->>'kind' = 'LIVES_AT'
            RETURNING e.to_id""", org_id, sorted(set(record_ids)))
    moved = sorted({r["to_id"] for r in keys})
    await _token_keys(tx, org_id, moved, token, now)
    note_tokened_keys(org_id, moved)
    return moved


async def _hard_delete_marks(tx: Tx, org_id: str, record_ids: list[str]) -> None:
    """Before ``record_ids`` are removed, in the same unit: a token on each key they live at, and their link state and
    key edges gone."""
    if not record_ids:
        return
    token, now = link_mark_params()
    ids = sorted(set(record_ids))
    live = await tx.fetch("""/* pipeshub:graph.link_hard_delete_keys */ SELECT DISTINCT e.to_id FROM graph.edges e
        WHERE e.org_id = $1 AND e.coll = 'linkRefs' AND e.from_coll = 'records' AND e.from_id = ANY($2::text[])
          AND e.ekey = 'at' AND e.doc->>'kind' = 'LIVES_AT'""", org_id, ids)
    keys = sorted(r["to_id"] for r in live)
    await _token_keys(tx, org_id, keys, token, now)
    await tx.execute("""/* pipeshub:graph.link_hard_delete_edges */ DELETE FROM graph.edges e
        WHERE e.org_id = $1 AND e.coll = 'linkRefs' AND e.from_coll = 'records' AND e.from_id = ANY($2::text[])""", org_id, ids)
    await tx.execute("""/* pipeshub:graph.link_hard_delete_states */ DELETE FROM graph.nodes n
        WHERE n.org_id = $1 AND n.coll = 'linkStates' AND n.id = ANY($2::text[])""", org_id, ids)
    note_tokened_keys(org_id, keys)


async def _token_keys(tx: Tx, org_id: str, keys: list[str], token: str, now: int) -> None:
    if keys:
        await tx.execute("""/* pipeshub:graph.link_token_keys */ UPDATE graph.nodes n
            SET doc = (n.doc - 'cursor') || jsonb_build_object('token', $3::text, 'tokenAt', $4::bigint)
            WHERE n.org_id = $1 AND n.coll = 'linkKeys' AND n.id = ANY($2::text[])""", org_id, keys, token, now)


async def _ensure_keys(tx: Tx, org_id: str, keys: list[str]) -> None:
    if keys:
        await tx.execute("""/* pipeshub:graph.link_ensure_keys */ INSERT INTO graph.nodes (org_id, coll, id, doc)
            SELECT $1, 'linkKeys', k, jsonb_build_object('id', k, 'orgId', $1::text) FROM unnest($2::text[]) AS k ORDER BY k
            ON CONFLICT (org_id, coll, id) DO NOTHING""", org_id, sorted(set(keys)))


class LinkKeysMixin:
    async def replace_record_refs(
        self, org_id: str, rows: list[dict], token: str, now_ms: int, transaction: str | None = None,
    ) -> list[str]:
        if not rows:
            return []
        rows = sorted(rows, key=lambda r: r["id"])
        edges = [{"id": row["id"], "key": ref["key"], "ekey": _ref_ekey(ref["relation"], row["part"]),
                  "doc": {"kind": "REFERS_TO", "relation": ref["relation"], "matchedBy": ref["matchedBy"],
                          "part": row["part"]}}
                 for row in rows for ref in row["refs"]]

        async def body(tx: Tx) -> list[str]:
            # The digest decides under the record's row lock: the UPDATE re-reads a row a concurrent save changed once
            # that save's lock is released. A row whose digest is stored already is skipped whole (no edge, no work);
            # a row that names the digest it expects is written only while the record still holds that one.
            stored = await tx.fetch("""/* pipeshub:graph.link_refs_digest */ UPDATE graph.nodes n
                SET doc = n.doc || jsonb_build_object('linkRefsDigest', x.digest)
                FROM jsonb_to_recordset($2::jsonb) AS x(id text, digest text, conditional boolean, expect text)
                WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = x.id
                  AND CASE WHEN x.conditional THEN (n.doc->>'linkRefsDigest') IS NOT DISTINCT FROM x.expect
                           ELSE (n.doc->>'linkRefsDigest') IS DISTINCT FROM x.digest END RETURNING n.id""",
                org_id, _j([{"id": r["id"], "digest": r["digest"], "conditional": r.get("expect") is not None,
                             "expect": (r.get("expect") or {}).get("digest")} for r in rows]))
            present = {r["id"] for r in stored}
            if not present:
                return []
            await _ensure_keys(tx, org_id, [e["key"] for e in edges if e["id"] in present])
            await tx.execute("""/* pipeshub:graph.link_refs_clear */ DELETE FROM graph.edges e
                USING jsonb_to_recordset($2::jsonb) AS x(id text, part text)
                WHERE e.org_id = $1 AND e.coll = 'linkRefs' AND e.from_coll = 'records' AND e.from_id = x.id
                  AND e.ekey <> 'at' AND e.doc->>'part' = x.part""",
                org_id, _j([{"id": r["id"], "part": r["part"]} for r in rows if r["id"] in present]))
            await tx.execute("""/* pipeshub:graph.link_refs_insert */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                SELECT $1, 'linkRefs', 'records', x.id, 'linkKeys', x.key, x.ekey, x.doc
                FROM jsonb_to_recordset($2::jsonb) AS x(id text, key text, ekey text, doc jsonb)
                ON CONFLICT (org_id, coll, from_id, from_coll, to_id, to_coll, ekey) DO UPDATE SET doc = EXCLUDED.doc""",
                org_id, _j([e for e in edges if e["id"] in present]))
            wanted = [r["id"] for r in rows if r["id"] in present and (r["refs"] or r.get("ensureState"))]
            others = [r["id"] for r in rows if r["id"] in present and r["id"] not in wanted]
            done = await tx.fetch("""/* pipeshub:graph.link_state_work */ INSERT INTO graph.nodes (org_id, coll, id, doc)
                SELECT $1, 'linkStates', h, jsonb_build_object('id', h, 'orgId', $1::text, 'rev', 0, 'work', $3::text, 'workAt', $4::bigint)
                FROM unnest($2::text[]) AS h ORDER BY h
                ON CONFLICT (org_id, coll, id) DO UPDATE SET doc = graph.nodes.doc || jsonb_build_object('work', $3::text, 'workAt', $4::bigint)
                RETURNING id""", org_id, wanted, token, now_ms)
            kept = await tx.fetch("""/* pipeshub:graph.link_state_rework */ UPDATE graph.nodes n
                SET doc = n.doc || jsonb_build_object('work', $3::text, 'workAt', $4::bigint)
                WHERE n.org_id = $1 AND n.coll = 'linkStates' AND n.id = ANY($2::text[]) RETURNING n.id""",
                org_id, others, token, now_ms)
            return sorted({r["id"] for r in done} | {r["id"] for r in kept})

        return await self._q(body, transaction, write=True)

    async def attach_link_keys(
        self, org_id: str, rows: list[dict], token: str, now_ms: int, transaction: str | None = None,
    ) -> dict[str, list[str]]:
        if not rows:
            return {"keys": [], "holders": []}
        rows = sorted(rows, key=lambda r: r["id"])

        async def body(tx: Tx) -> dict[str, list[str]]:
            # The kind is read from the stored record under its row lock: a soft delete of it waits for this unit.
            stored = await tx.fetch("""/* pipeshub:graph.link_attach_read */ SELECT n.id, n.doc->>'linkKeysDigest' AS digest,
                    CASE WHEN (coalesce(n.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb AND coalesce(n.doc->'isPlaceholder', 'false'::jsonb) <> 'true'::jsonb AND coalesce(n.doc->>'recordType', '') <> 'LINK') THEN 'LIVES_AT'
                         WHEN n.doc->'isDeleted' = 'true'::jsonb AND coalesce(n.doc->'isPlaceholder', 'false'::jsonb) <> 'true'::jsonb THEN 'LIVED_AT'
                    END AS kind
                FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = ANY($2::text[])
                ORDER BY n.id FOR UPDATE""", org_id, [r["id"] for r in rows])
            # Decided under the row lock just taken: a row whose digest is stored already writes nothing of the
            # record (its link state's origin is still checked below); a row that names the digest it expects is
            # written only while the record still holds that one.
            expected = {r["id"]: r["expect"].get("digest") for r in rows if r.get("expect") is not None}
            digests = {r["id"]: r["digest"] for r in rows}
            kinds = {r["id"]: r["kind"] for r in stored if (r["digest"] == expected[r["id"]] if r["id"] in expected
                                                              else r["digest"] != digests[r["id"]])}
            unchanged = {r["id"] for r in stored if r["id"] not in expected and r["digest"] == digests[r["id"]]}
            have_rows = await tx.fetch("""/* pipeshub:graph.link_attach_have */ SELECT e.from_id, e.to_id, e.doc FROM graph.edges e
                WHERE e.org_id = $1 AND e.coll = 'linkRefs' AND e.from_coll = 'records' AND e.from_id = ANY($2::text[]) AND e.ekey = 'at'""",
                org_id, list(kinds))
            have: dict[str, dict[str, dict]] = {}
            for r in have_rows:
                have.setdefault(r["from_id"], {})[r["to_id"]] = _doc(r["doc"])
            stale, fresh, tokened, changed = [], [], set(), set()
            for row in rows:
                if row["id"] not in kinds:
                    continue
                kind = kinds[row["id"]]
                wanted = {k["key"]: k.get("origin") for k in row["keys"]} if kind else {}
                dependent = bool(row.get("dependent"))
                mine = have.get(row["id"], {})
                for key, doc in mine.items():
                    same = key in wanted and doc.get("kind") == kind and doc.get("origin") == wanted[key] \
                        and bool(doc.get("dependent")) == dependent
                    if not same:
                        stale.append({"id": row["id"], "key": key})
                        changed.add(row["id"])
                        if doc.get("kind") == "LIVES_AT":
                            tokened.add(key)
                for key, origin in wanted.items():
                    doc = mine.get(key)
                    if doc is not None and doc.get("kind") == kind and doc.get("origin") == origin \
                            and bool(doc.get("dependent")) == dependent:
                        continue
                    fresh.append({"id": row["id"], "key": key,
                                  "doc": {"kind": kind, "origin": origin, "dependent": dependent}})
                    changed.add(row["id"])
                    if kind == "LIVES_AT":
                        tokened.add(key)
            await tx.execute("""/* pipeshub:graph.link_keys_digest */ UPDATE graph.nodes n
                SET doc = n.doc || jsonb_build_object('linkKeysDigest', x.digest)
                FROM jsonb_to_recordset($2::jsonb) AS x(id text, digest text)
                WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = x.id""",
                org_id, _j([{"id": r["id"], "digest": r["digest"]} for r in rows if r["id"] in kinds]))
            if stale:
                await tx.execute("""/* pipeshub:graph.link_attach_remove */ DELETE FROM graph.edges e
                    USING jsonb_to_recordset($2::jsonb) AS x(id text, key text)
                    WHERE e.org_id = $1 AND e.coll = 'linkRefs' AND e.from_coll = 'records' AND e.from_id = x.id
                      AND e.to_coll = 'linkKeys' AND e.to_id = x.key AND e.ekey = 'at'""", org_id, _j(stale))
            if fresh:
                await _ensure_keys(tx, org_id, [f["key"] for f in fresh])
                await tx.execute("""/* pipeshub:graph.link_attach_insert */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                    SELECT $1, 'linkRefs', 'records', x.id, 'linkKeys', x.key, 'at', x.doc
                    FROM jsonb_to_recordset($2::jsonb) AS x(id text, key text, doc jsonb)
                    ON CONFLICT (org_id, coll, from_id, from_coll, to_id, to_coll, ekey) DO UPDATE SET doc = EXCLUDED.doc""",
                    org_id, _j(fresh))
            await _token_keys(tx, org_id, sorted(tokened), token, now_ms)
            origins = [{"id": r["id"], "origin": r.get("origin"), "changed": r["id"] in changed}
                       for r in rows if r["id"] in kinds or r["id"] in unchanged]
            worked = await tx.fetch("""/* pipeshub:graph.link_attach_state */ UPDATE graph.nodes n
                SET doc = (n.doc - 'origin') || jsonb_strip_nulls(jsonb_build_object('origin', x.origin))
                          || jsonb_build_object('work', $3::text, 'workAt', $4::bigint)
                FROM jsonb_to_recordset($2::jsonb) AS x(id text, origin text, changed boolean)
                WHERE n.org_id = $1 AND n.coll = 'linkStates' AND n.id = x.id
                  AND (x.changed OR (n.doc->>'origin') IS DISTINCT FROM x.origin)
                RETURNING n.id""", org_id, _j(origins), token, now_ms)
            return {"keys": sorted(tokened), "holders": sorted(r["id"] for r in worked)}

        return await self._q(body, transaction, write=True)

    async def set_link_eligibility(
        self, org_id: str, record_ids: list[str], token: str, now_ms: int, *, live: bool,
        transaction: str | None = None,
    ) -> list[str]:
        if not record_ids:
            return []
        return await self._q(lambda tx: _move_eligibility(tx, org_id, record_ids, live=live, token=token, now=now_ms),
                             transaction, write=True)

    async def materialise_links(
        self, org_id: str, holders: dict[str, str | None], transaction: str | None = None,
    ) -> dict[str, int]:
        if not holders:
            return {"locked": 0, "written": 0, "removed": 0, "cleared": 0}
        ids = sorted(holders)

        async def body(tx: Tx) -> dict[str, int]:
            locked = await tx.fetch("""/* pipeshub:graph.link_materialise_lock */ SELECT n.id FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = 'linkStates' AND n.id = ANY($2::text[]) ORDER BY n.id FOR UPDATE""", org_id, ids)
            locked_ids = [r["id"] for r in locked]
            if not locked_ids:
                return {"locked": 0, "written": 0, "removed": 0, "cleared": 0}
            await tx.execute("""/* pipeshub:graph.link_materialise_rev */ UPDATE graph.nodes n
                SET doc = n.doc || jsonb_build_object('rev', coalesce((n.doc->>'rev')::bigint, 0) + 1)
                WHERE n.org_id = $1 AND n.coll = 'linkStates' AND n.id = ANY($2::text[])""", org_id, locked_ids)
            wanted = await tx.fetch("""/* pipeshub:graph.link_materialise_read */
                SELECT ref.from_id AS holder, ref.doc->>'relation' AS relation, min(ref.doc->>'matchedBy') AS matched_by, best.id AS target
                FROM graph.edges ref
                JOIN graph.nodes st ON st.org_id = $1 AND st.coll = 'linkStates' AND st.id = ref.from_id
                CROSS JOIN LATERAL (
                    SELECT CASE WHEN ref.doc->>'matchedBy' = 'key' THEN coalesce(
                            (SELECT c.id FROM (SELECT t.id, l.doc FROM graph.edges l
                                JOIN graph.nodes t ON t.org_id = $1 AND t.coll = 'records' AND t.id = l.from_id
                                WHERE l.org_id = $1 AND l.coll = 'linkRefs' AND l.to_id = ref.to_id AND l.ekey = 'at'
                                  AND l.doc->>'kind' = 'LIVES_AT' AND (coalesce(t.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb AND coalesce(t.doc->'isPlaceholder', 'false'::jsonb) <> 'true'::jsonb AND coalesce(t.doc->>'recordType', '') <> 'LINK')
                                  AND coalesce(l.doc->'dependent', 'false'::jsonb) <> 'true'::jsonb
                                  AND st.doc->>'origin' IS NOT NULL AND l.doc->>'origin' = st.doc->>'origin'
                                ORDER BY t.id LIMIT 1) c),
                            -- A bare key is ambiguous when two sites have it; two copies of the issue on one site are not.
                            (SELECT CASE WHEN (SELECT count(*) FROM (SELECT DISTINCT coalesce(l.doc->>'origin', '') FROM graph.edges l
                                JOIN graph.nodes t ON t.org_id = $1 AND t.coll = 'records' AND t.id = l.from_id
                                WHERE l.org_id = $1 AND l.coll = 'linkRefs' AND l.to_id = ref.to_id AND l.ekey = 'at'
                                  AND l.doc->>'kind' = 'LIVES_AT' AND (coalesce(t.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb AND coalesce(t.doc->'isPlaceholder', 'false'::jsonb) <> 'true'::jsonb AND coalesce(t.doc->>'recordType', '') <> 'LINK')
                                  AND coalesce(l.doc->'dependent', 'false'::jsonb) <> 'true'::jsonb
                                LIMIT 2) s) = 1 THEN (SELECT t.id FROM graph.edges l
                                JOIN graph.nodes t ON t.org_id = $1 AND t.coll = 'records' AND t.id = l.from_id
                                WHERE l.org_id = $1 AND l.coll = 'linkRefs' AND l.to_id = ref.to_id AND l.ekey = 'at'
                                  AND l.doc->>'kind' = 'LIVES_AT' AND (coalesce(t.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb AND coalesce(t.doc->'isPlaceholder', 'false'::jsonb) <> 'true'::jsonb AND coalesce(t.doc->>'recordType', '') <> 'LINK')
                                  AND coalesce(l.doc->'dependent', 'false'::jsonb) <> 'true'::jsonb
                                ORDER BY t.id LIMIT 1) END))
                        ELSE (SELECT t.id FROM graph.edges l
                                JOIN graph.nodes t ON t.org_id = $1 AND t.coll = 'records' AND t.id = l.from_id
                                WHERE l.org_id = $1 AND l.coll = 'linkRefs' AND l.to_id = ref.to_id AND l.ekey = 'at'
                                  AND l.doc->>'kind' = 'LIVES_AT' AND (coalesce(t.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb AND coalesce(t.doc->'isPlaceholder', 'false'::jsonb) <> 'true'::jsonb AND coalesce(t.doc->>'recordType', '') <> 'LINK')
                                ORDER BY coalesce(l.doc->'dependent', 'false'::jsonb) = 'true'::jsonb, t.id LIMIT 1)
                    END AS id) best
                WHERE ref.org_id = $1 AND ref.coll = 'linkRefs' AND ref.from_coll = 'records' AND ref.from_id = ANY($2::text[])
                  AND ref.ekey <> 'at' AND best.id IS NOT NULL AND best.id <> ref.from_id
                GROUP BY ref.from_id, ref.doc->>'relation', best.id""", org_id, locked_ids)
            want = [{"holder": r["holder"], "target": r["target"], "relation": r["relation"], "matchedBy": r["matched_by"]}
                    for r in wanted]
            removed = await tx.fetchval("""/* pipeshub:graph.link_materialise_remove */ WITH d AS (DELETE FROM graph.edges e
                WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.from_coll = 'records' AND e.from_id = ANY($2::text[])
                  AND e.to_coll = 'records' AND e.doc->>'matchedBy' = ANY($4::text[])
                  AND NOT EXISTS (SELECT 1 FROM jsonb_to_recordset($3::jsonb) AS w(holder text, target text, relation text)
                                  WHERE w.holder = e.from_id AND w.target = e.to_id AND w.relation = e.doc->>'relationshipType')
                RETURNING 1) SELECT count(*) FROM d""", org_id, locked_ids, _j(want), _ADDRESS_MATCHED)
            now = get_epoch_timestamp_in_ms()
            written = await tx.fetchval("""/* pipeshub:graph.link_materialise_write */ WITH i AS (
                INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                SELECT $1, 'nodeRelations', 'records', w.holder, 'records', w.target, w.relation,
                       jsonb_build_object('relationshipType', w.relation, 'constraintName', '', 'matchedBy', w."matchedBy",
                                          'createdAtTimestamp', $3::bigint, 'updatedAtTimestamp', $3::bigint)
                FROM jsonb_to_recordset($2::jsonb) AS w(holder text, target text, relation text, "matchedBy" text)
                WHERE EXISTS (SELECT 1 FROM graph.nodes t WHERE t.org_id = $1 AND t.coll = 'records' AND t.id = w.target)
                ORDER BY w.holder, w.target
                ON CONFLICT (org_id, coll, from_id, from_coll, to_id, to_coll, ekey) DO NOTHING RETURNING 1) SELECT count(*) FROM i""",
                org_id, _j(want), now)
            tokens = [{"id": hid, "token": holders[hid]} for hid in locked_ids]
            cleared = await tx.fetchval("""/* pipeshub:graph.link_materialise_clear */ WITH u AS (UPDATE graph.nodes n
                SET doc = n.doc - 'work' - 'workAt'
                FROM jsonb_to_recordset($2::jsonb) AS g(id text, token text)
                WHERE n.org_id = $1 AND n.coll = 'linkStates' AND n.id = g.id AND g.token IS NOT NULL AND n.doc->>'work' = g.token
                RETURNING 1) SELECT count(*) FROM u""", org_id, _j(tokens))
            await tx.execute("""/* pipeshub:graph.link_materialise_drop_state */ DELETE FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = 'linkStates' AND n.id = ANY($2::text[]) AND NOT n.doc ? 'work'
                  AND NOT EXISTS (SELECT 1 FROM graph.edges r WHERE r.org_id = $1 AND r.coll = 'linkRefs' AND r.from_coll = 'records'
                                  AND r.from_id = n.id AND r.ekey <> 'at')
                  AND NOT EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.from_coll = 'records'
                                  AND e.from_id = n.id AND e.doc->>'matchedBy' = ANY($3::text[]))""",
                org_id, locked_ids, _ADDRESS_MATCHED)
            return {"locked": len(locked_ids), "written": int(written or 0), "removed": int(removed or 0),
                    "cleared": int(cleared or 0)}

        return await self._q(body, transaction, write=True, isolation="read_committed")

    async def link_referrers(
        self, org_id: str, key: str, after: str | None, limit: int, transaction: str | None = None,
    ) -> list[str]:
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.link_referrers */ SELECT DISTINCT e.from_id FROM graph.edges e
            WHERE e.org_id = $1 AND e.coll = 'linkRefs' AND e.to_id = $2 AND e.ekey <> 'at' AND e.from_coll = 'records'
              AND ($3::text IS NULL OR e.from_id > $3) ORDER BY e.from_id LIMIT $4""", org_id, key, after, limit), transaction)
        return [r["from_id"] for r in rows]

    async def link_key_states(self, org_id: str, keys: list[str], transaction: str | None = None) -> dict[str, dict]:
        if not keys:
            return {}
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.link_key_states */ SELECT n.id, n.doc->>'token' AS token, n.doc->>'cursor' AS cursor
            FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'linkKeys' AND n.id = ANY($2::text[])""", org_id, list(keys)), transaction)
        return {r["id"]: {"token": r["token"], "cursor": r["cursor"]} for r in rows}

    async def finish_key_probe(
        self, org_id: str, key: str, token: str | None, cursor: str | None, transaction: str | None = None,
    ) -> bool:
        async def body(tx: Tx) -> bool:
            done = await tx.fetchval("""/* pipeshub:graph.link_finish_probe */ WITH u AS (UPDATE graph.nodes n
                SET doc = CASE WHEN $4::text IS NULL THEN n.doc - 'token' - 'tokenAt' - 'cursor'
                               ELSE n.doc || jsonb_build_object('cursor', $4::text) END
                WHERE n.org_id = $1 AND n.coll = 'linkKeys' AND n.id = $2 AND (n.doc->>'token') IS NOT DISTINCT FROM $3::text
                RETURNING 1) SELECT count(*) FROM u""", org_id, key, token, cursor)
            if done:
                await tx.execute("""/* pipeshub:graph.link_join_pending */ UPDATE graph.nodes t
                    SET doc = CASE WHEN $3::boolean THEN t.doc || '{"linksJoinPending": true}'::jsonb ELSE t.doc - 'linksJoinPending' END
                    FROM graph.edges l
                    WHERE l.org_id = $1 AND l.coll = 'linkRefs' AND l.to_id = $2 AND l.ekey = 'at' AND l.doc->>'kind' = 'LIVES_AT'
                      AND t.org_id = $1 AND t.coll = 'records' AND t.id = l.from_id
                      AND ((t.doc ? 'linksJoinPending') <> $3::boolean)""", org_id, key, cursor is not None)
            return bool(done)

        return await self._q(body, transaction, write=True)

    async def owed_link_holders(self, before_ms: int, limit: int) -> list[OwedLinkHolder]:
        rows = await self._system_owed(
            "/* pipeshub:graph.system_owed_link_states */ SELECT org_id, node_id, work, at_ms FROM graph.system_owed_link_states($1::jsonb, $2)",
            before_ms, limit)
        return [OwedLinkHolder.of(*row) for row in rows]

    async def owed_link_keys(self, before_ms: int, limit: int) -> list[OwedLinkKey]:
        rows = await self._system_owed(
            "/* pipeshub:graph.system_owed_link_keys */ SELECT org_id, node_id, token, cursor_id, at_ms FROM graph.system_owed_link_keys($1::jsonb, $2)",
            before_ms, limit)
        return [OwedLinkKey.of(*row) for row in rows]

    async def _system_owed(self, sql: str, before_ms: int, limit: int) -> list:
        # A cross-org read: the vetted function answers a system-scope unit only.
        with system("link_reconcile"):
            return await self._system_read(lambda tx: tx.fetch(sql, str(int(before_ms)), min(limit, MAX_OWED_PAGE)))

    async def link_backfill_page(self, org_id: str, after: str | None, limit: int) -> list[dict]:
        rows = await self._q(lambda tx: tx.fetch(
            _BACKFILL_PAGE, org_id, after, limit, LINK_BACKFILL_HOLDER_URLS), None)
        return [dict(r) for r in rows]

    async def link_catchup_page(self, org_id: str, connector_id: str, since: int | float, after_id: str,
                                limit: int) -> list[dict]:
        # The page is a range of ``nodes_record_change`` (graph_0038), through a vetted read: row-level security keeps a plain
        # statement from that index.
        sql = _CATCH_UP_PAGE if 0 < len(connector_id) <= 200 and len(after_id) <= 200 and 0 < limit <= 1000 else _CATCH_UP_PAGE_LONG
        rows = await self._q(lambda tx: tx.fetch(
            sql, org_id, connector_id, Decimal(str(since)), LINK_BACKFILL_HOLDER_URLS, after_id, limit), None)
        return [{**r, "updatedAtTimestamp": _number(r["updatedAtTimestamp"])} for r in map(dict, rows)]
