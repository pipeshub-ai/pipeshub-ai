"""Link keys on ArangoDB: the statements that link records of different connectors the same whatever order they are saved in.

Key nodes are ``linkKeys`` documents, each holder's state a ``linkStates`` document (key: the record's id), and the
``REFERS_TO`` / ``LIVES_AT`` / ``LIVED_AT`` edges ``linkRefs`` edges told apart by ``kind``. A ``LINKED_TO`` edge
derived from them is a ``recordLinks`` edge with ``matchedBy``.

AQL cannot read a collection after it wrote it in one query, so a method that writes and then reads runs its queries
in one stream transaction (the caller's, or one of its own retried on a write-write conflict). A conflict is what
makes the holder's state document a lock here: a materialise writes it before it reads, so a save that changed it
since the materialise's snapshot makes one of the two fail and run again.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from typing import TYPE_CHECKING, Any

from app.services.graph_db.common.link_marks import (
    LINK_BACKFILL_HOLDER_URLS,
    OwedLinkHolder,
    OwedLinkKey,
    note_tokened_keys,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

LINK_KEYS = "linkKeys"
LINK_STATES = "linkStates"
LINK_REFS = "linkRefs"
RECORD_LINKS = "recordLinks"
RECORDS = "records"
_ADDRESS_MATCHED = ["url", "key"]
# Write-write conflicts a link unit of its own runs again before it gives up (the work stays owed for the lanes).
MAX_LINK_CONFLICT_RETRIES = 5
_WRITES = [LINK_KEYS, LINK_STATES, LINK_REFS, RECORD_LINKS, RECORDS]

LINK_KEY_INDEXES = (
    (LINK_KEYS, ["tokenAt"], True),
    (LINK_KEYS, ["cursor"], True),
    (LINK_STATES, ["workAt"], True),
    (LINK_REFS, ["kind", "_to"], False),
)


def _eligible(var: str) -> str:
    return (f"({var}.isDeleted != true AND {var}.isPlaceholder != true AND {var}.recordType != 'LINK')")


def eligibility_moves_aql(records_expr: str, *, live: bool) -> str:
    """AQL that moves the key edges of the record documents in ``records_expr`` (an array expression) for a soft delete
    (``live`` false) or a restore, and sets a token on each key whose ``LIVES_AT`` changed. A statement of its own
    after the eligibility write, in the same transaction: AQL cannot read the records it just updated. Returns
    ``[orgId, key]`` pairs. Needs ``@link_token`` and ``@link_now``."""
    src, dst = ("LIVED_AT", "LIVES_AT") if live else ("LIVES_AT", "LIVED_AT")
    gate = f"FILTER {_eligible('r')}" if live else ""
    return f"""
    LET moved = (
        FOR r IN {records_expr}
            {gate}
            FOR e IN {LINK_REFS}
                FILTER e._from == r._id AND e.kind == '{src}'
                UPDATE e WITH {{kind: '{dst}'}} IN {LINK_REFS}
                RETURN DISTINCT PARSE_IDENTIFIER(e._to).key
    )
    FOR k IN moved
        SORT k
        UPDATE {{_key: k}} WITH {{token: @link_token, tokenAt: @link_now, cursor: null}} IN {LINK_KEYS}
            OPTIONS {{keepNull: true}}
        RETURN [NEW.orgId, NEW._key]
    """


def hard_delete_aql(ids_expr: str) -> str:
    """AQL a hard delete runs before it removes the records whose keys are in ``ids_expr``: a token on each key they
    live at, then their link state documents and link edges go. Returns ``[orgId, key]`` pairs."""
    return f"""
    LET link_ids = {ids_expr}
    LET link_froms = (FOR i IN link_ids RETURN CONCAT('{RECORDS}/', i))
    LET link_live = UNIQUE(
        FOR e IN {LINK_REFS} FILTER e._from IN link_froms AND e.kind == 'LIVES_AT' RETURN PARSE_IDENTIFIER(e._to).key
    )
    LET link_states_gone = (
        FOR i IN link_ids
            LET st = DOCUMENT('{LINK_STATES}', i)
            FILTER st != null
            REMOVE st IN {LINK_STATES}
            RETURN 1
    )
    LET link_edges_gone = (
        FOR e IN {LINK_REFS} FILTER e._from IN link_froms REMOVE e IN {LINK_REFS} RETURN 1
    )
    FOR k IN link_live
        SORT k
        UPDATE {{_key: k}} WITH {{token: @link_token, tokenAt: @link_now, cursor: null}} IN {LINK_KEYS}
            OPTIONS {{keepNull: true}}
        RETURN [NEW.orgId, NEW._key]
    """


def link_mark_params() -> dict[str, Any]:
    return {"link_token": uuid.uuid4().hex, "link_now": get_epoch_timestamp_in_ms()}


def note_marked(pairs: list | None) -> None:
    by_org: dict[str, list[str]] = {}
    for pair in pairs or []:
        if pair and pair[0] and pair[1]:
            by_org.setdefault(pair[0], []).append(pair[1])
    for org_id, keys in by_org.items():
        note_tokened_keys(org_id, keys)


def _backfill_row(*extra: str) -> str:
    """The AQL that turns ``r`` into a backfill or catch-up row, from its holder when it is a ``LINK`` record; ``extra``
    adds fields to the row."""
    extra_fields = "".join(f", {e}" for e in extra)
    return f"""
                LET holder = r.recordType == 'LINK' ? FIRST(
                    FOR e IN nodeRelations FILTER e._to == r._id AND e.relationshipType == 'PARENT_CHILD'
                        LET h = DOCUMENT(e._from) FILTER h != null AND h.orgId == @org
                        SORT h._key LIMIT 1 RETURN h) : null
                LET holderUrls = holder != null AND holder.linkRefsDigest == null ? (
                    FOR c IN nodeRelations FILTER c._from == holder._id AND c.relationshipType == 'PARENT_CHILD'
                        LET l = DOCUMENT(c._to)
                        FILTER l != null AND l.recordType == 'LINK' AND l.orgId == @org AND l.webUrl != null
                        FILTER l.isDeleted != true OR (holder.isDeleted == true AND l.deleteBatchId != null
                            AND l.deleteBatchId == holder.deleteBatchId)
                        SORT l._key LIMIT @holder_urls RETURN l.webUrl) : []
                RETURN {{id: r._key, webUrl: r.webUrl, recordType: r.recordType, isDependentNode: r.isDependentNode,
                         isPlaceholder: r.isPlaceholder, isDeleted: r.isDeleted, linkKeysDigest: r.linkKeysDigest,
                         linkRefsDigest: r.linkRefsDigest, holderId: holder._key,
                         holderRefsDigest: holder.linkRefsDigest, holderUrls{extra_fields}}}
"""


class ArangoLinkKeysMixin:
    http_client: Any

    async def _link_unit(self, body: Callable[[str], Awaitable[Any]], transaction: str | None) -> Any:  # noqa: ANN401
        """``body`` in the caller's transaction, or in one of its own run again on a write-write conflict."""
        if transaction:
            return await body(transaction)
        for attempt in range(MAX_LINK_CONFLICT_RETRIES + 1):
            txn = await self.begin_transaction(read=[RECORDS, LINK_REFS, LINK_KEYS, LINK_STATES, RECORD_LINKS],
                                               write=_WRITES)
            try:
                result = await body(txn)
                await self.commit_transaction(txn)
                return result
            except Exception as exc:
                await self.rollback_transaction(txn)
                if attempt >= MAX_LINK_CONFLICT_RETRIES or not self.is_write_conflict(exc):
                    raise
                await asyncio.sleep(random.uniform(0, 0.05 * (2 ** attempt)))
        raise RuntimeError("unreachable")

    async def _link_hard_delete(self, record_ids: list[str], transaction: str | None) -> None:
        """Before records are removed: a token on each key they live at, and their link state and key edges gone, in
        the caller's transaction (or a statement of its own)."""
        if not record_ids:
            return
        note_marked(await self._aql(hard_delete_aql("@link_ids"), {"link_ids": list(record_ids), **link_mark_params()},
                                    transaction))

    async def _aql(self, query: str, bind: dict[str, Any], txn: str | None) -> list:
        return list(await self.http_client.execute_aql(query, bind, txn_id=txn) or [])

    async def replace_record_refs(
        self, org_id: str, rows: list[dict], token: str, now_ms: int, transaction: str | None = None,
    ) -> list[str]:
        if not rows:
            return []
        rows = sorted(rows, key=lambda r: r["id"])

        async def body(txn: str) -> list[str]:
            nonlocal rows
            # Read in the transaction's snapshot: a save that commits after it conflicts with the writes below. A row
            # whose digest is stored already is skipped whole (no edge, no work); a row that names the digest it
            # expects is written only while the record still holds that one.
            current = set(await self._aql(f"""
                FOR row IN @rows
                    LET r = DOCUMENT('{RECORDS}', row.id)
                    FILTER r != null AND r.orgId == @org
                    FILTER row.expect == null ? NOT_NULL(r.linkRefsDigest, '') != row.digest
                        : NOT_NULL(r.linkRefsDigest, '') == NOT_NULL(row.expect.digest, '')
                    RETURN row.id
                """, {"rows": [{"id": r["id"], "digest": r["digest"], "expect": r.get("expect")} for r in rows],
                      "org": org_id}, txn))
            rows = [row for row in rows if row["id"] in current]
            if not rows:
                return []
            keys = sorted({ref["key"] for row in rows for ref in row["refs"]})
            await self._aql(f"""
                FOR k IN @keys
                    INSERT {{_key: k, orgId: @org}} INTO {LINK_KEYS} OPTIONS {{overwriteMode: "ignore"}}
                """, {"keys": keys, "org": org_id}, txn)
            await self._aql(f"""
                FOR row IN @rows
                    LET r = DOCUMENT('{RECORDS}', row.id)
                    FILTER r != null AND r.orgId == @org
                    UPDATE r WITH {{linkRefsDigest: row.digest}} IN {RECORDS}
                """, {"rows": rows, "org": org_id}, txn)
            await self._aql(f"""
                FOR row IN @rows
                    FOR e IN {LINK_REFS}
                        FILTER e._from == CONCAT('{RECORDS}/', row.id) AND e.kind == 'REFERS_TO' AND e.part == row.part
                        REMOVE e IN {LINK_REFS}
                """, {"rows": rows}, txn)
            await self._aql(f"""
                FOR row IN @rows
                    FILTER DOCUMENT('{RECORDS}', row.id).orgId == @org
                    FOR ref IN row.refs
                        INSERT {{_from: CONCAT('{RECORDS}/', row.id), _to: CONCAT('{LINK_KEYS}/', ref.key),
                                 kind: 'REFERS_TO', relation: ref.relation, matchedBy: ref.matchedBy, part: row.part,
                                 orgId: @org}} INTO {LINK_REFS}
                """, {"rows": rows, "org": org_id}, txn)
            return await self._aql(f"""
                FOR row IN @rows
                    LET r = DOCUMENT('{RECORDS}', row.id)
                    FILTER r != null AND r.orgId == @org
                    LET st = DOCUMENT('{LINK_STATES}', row.id)
                    FILTER st != null OR LENGTH(row.refs) > 0 OR row.ensureState == true
                    UPSERT {{_key: row.id}}
                        INSERT {{_key: row.id, orgId: @org, rev: 0, work: @token, workAt: @now}}
                        UPDATE {{work: @token, workAt: @now}}
                        IN {LINK_STATES}
                    RETURN NEW._key
                """, {"rows": rows, "org": org_id, "token": token, "now": now_ms}, txn)

        return await self._link_unit(body, transaction)

    async def attach_link_keys(
        self, org_id: str, rows: list[dict], token: str, now_ms: int, transaction: str | None = None,
    ) -> dict[str, list[str]]:
        if not rows:
            return {"keys": [], "holders": []}
        prepared = [{**row, "keys": sorted(row["keys"], key=lambda k: k["key"]), "dependent": bool(row.get("dependent"))}
                    for row in sorted(rows, key=lambda r: r["id"])]

        async def body(txn: str) -> dict[str, list[str]]:
            # The kind of each record's edges is decided from the stored record, then the edges are re-pointed.
            plan = await self._aql(f"""
                FOR row IN @rows
                    LET r = DOCUMENT('{RECORDS}', row.id)
                    FILTER r != null AND r.orgId == @org
                    FILTER row.expect == null OR NOT_NULL(r.linkKeysDigest, '') == NOT_NULL(row.expect.digest, '')
                    LET unchanged = row.expect == null AND NOT_NULL(r.linkKeysDigest, '') == row.digest
                    LET kind = {_eligible("r")} ? 'LIVES_AT'
                        : (r.isDeleted == true AND r.isPlaceholder != true ? 'LIVED_AT' : null)
                    LET wanted = kind == null ? [] : row.keys
                    LET have = unchanged ? [] : (FOR e IN {LINK_REFS} FILTER e._from == r._id
                                AND e.kind IN ['LIVES_AT', 'LIVED_AT']
                                RETURN {{_key: e._key, key: PARSE_IDENTIFIER(e._to).key, kind: e.kind,
                                         origin: e.origin, dependent: e.dependent}})
                    LET stale = (FOR h IN have
                        LET w = FIRST(FOR x IN wanted FILTER x.key == h.key RETURN x)
                        FILTER w == null OR h.kind != kind OR h.origin != w.origin OR h.dependent != row.dependent
                        RETURN h)
                    LET fresh = unchanged ? [] : (FOR w IN wanted
                        FILTER LENGTH(FOR h IN have FILTER h.key == w.key AND h.kind == kind AND h.origin == w.origin
                                      AND h.dependent == row.dependent RETURN 1) == 0
                        RETURN w)
                    RETURN {{id: row.id, kind, stale, fresh, digest: row.digest, origin: row.origin,
                             dependent: row.dependent, unchanged}}
                """, {"rows": prepared, "org": org_id}, txn)
            # A row whose digest is stored already writes nothing of the record; its link state's origin is still
            # checked below.
            await self._aql(f"""
                FOR p IN @plan
                    FILTER NOT p.unchanged
                    UPDATE {{_key: p.id}} WITH {{linkKeysDigest: p.digest}} IN {RECORDS}
                """, {"plan": plan}, txn)
            await self._aql(f"""
                FOR p IN @plan FOR h IN p.stale REMOVE {{_key: h._key}} IN {LINK_REFS}
                """, {"plan": plan}, txn)
            new_keys = sorted({w["key"] for p in plan for w in p["fresh"]})
            await self._aql(f"""
                FOR k IN @keys INSERT {{_key: k, orgId: @org}} INTO {LINK_KEYS} OPTIONS {{overwriteMode: "ignore"}}
                """, {"keys": new_keys, "org": org_id}, txn)
            await self._aql(f"""
                FOR p IN @plan FOR w IN p.fresh
                    INSERT {{_from: CONCAT('{RECORDS}/', p.id), _to: CONCAT('{LINK_KEYS}/', w.key), kind: p.kind,
                             origin: w.origin, dependent: p.dependent, orgId: @org}} INTO {LINK_REFS}
                """, {"plan": plan, "org": org_id}, txn)
            tokened = sorted({h["key"] for p in plan for h in p["stale"] if h["kind"] == "LIVES_AT"}
                             | {w["key"] for p in plan if p["kind"] == "LIVES_AT" for w in p["fresh"]})
            if tokened:
                await self._aql(f"""
                    FOR k IN @keys
                        UPDATE {{_key: k}} WITH {{token: @token, tokenAt: @now, cursor: null}} IN {LINK_KEYS}
                            OPTIONS {{keepNull: true}}
                    """, {"keys": tokened, "token": token, "now": now_ms}, txn)
            holders = await self._aql(f"""
                FOR p IN @plan
                    LET st = DOCUMENT('{LINK_STATES}', p.id)
                    FILTER st != null AND (LENGTH(p.stale) + LENGTH(p.fresh) > 0 OR st.origin != p.origin)
                    UPDATE st WITH {{origin: p.origin, work: @token, workAt: @now}} IN {LINK_STATES}
                        OPTIONS {{keepNull: true}}
                    RETURN NEW._key
                """, {"plan": plan, "token": token, "now": now_ms}, txn)
            return {"keys": tokened, "holders": holders}

        return await self._link_unit(body, transaction)

    async def set_link_eligibility(
        self, org_id: str, record_ids: list[str], token: str, now_ms: int, *, live: bool,
        transaction: str | None = None,
    ) -> list[str]:
        if not record_ids:
            return []

        async def body(txn: str) -> list[str]:
            pairs = await self._aql(
                eligibility_moves_aql(
                    f"(FOR i IN @ids LET r = DOCUMENT('{RECORDS}', i) FILTER r != null AND r.orgId == @org RETURN r)",
                    live=live),
                {"ids": sorted(set(record_ids)), "org": org_id, "link_token": token, "link_now": now_ms}, txn)
            return sorted({p[1] for p in pairs})

        return await self._link_unit(body, transaction)

    async def materialise_links(
        self, org_id: str, holders: dict[str, str | None], transaction: str | None = None,
    ) -> dict[str, int]:
        if not holders:
            return {"locked": 0, "written": 0, "removed": 0, "cleared": 0}
        given = [{"id": hid, "token": tok} for hid, tok in sorted(holders.items())]

        async def body(txn: str) -> dict[str, int]:
            locked = await self._aql(f"""
                FOR g IN @given
                    LET st = DOCUMENT('{LINK_STATES}', g.id)
                    FILTER st != null AND st.orgId == @org
                    UPDATE st WITH {{rev: (st.rev || 0) + 1}} IN {LINK_STATES}
                    RETURN {{id: g.id, token: g.token}}
                """, {"given": given, "org": org_id}, txn)
            if not locked:
                return {"locked": 0, "written": 0, "removed": 0, "cleared": 0}
            plan = await self._aql(f"""
                FOR g IN @locked
                    LET st = DOCUMENT('{LINK_STATES}', g.id)
                    LET h = CONCAT('{RECORDS}/', g.id)
                    LET wanted = (
                        FOR ref IN {LINK_REFS}
                            FILTER ref._from == h AND ref.kind == 'REFERS_TO'
                            // Bounded lookups, as on the other stores: a key can have any number of targets.
                            LET first = FIRST(
                                FOR l IN {LINK_REFS}
                                    FILTER l._to == ref._to AND l.kind == 'LIVES_AT'
                                    LET t = DOCUMENT(l._from)
                                    FILTER t != null AND t.orgId == @org AND {_eligible("t")}
                                    SORT l.dependent == true, t._key LIMIT 1
                                    RETURN t._key)
                            LET own = st.origin == null ? null : FIRST(
                                FOR l IN {LINK_REFS}
                                    FILTER l._to == ref._to AND l.kind == 'LIVES_AT' AND l.dependent != true
                                        AND l.origin == st.origin
                                    LET t = DOCUMENT(l._from)
                                    FILTER t != null AND t.orgId == @org AND {_eligible("t")}
                                    SORT t._key LIMIT 1
                                    RETURN t._key)
                            // A bare key is ambiguous when two sites have it; two copies of the issue on one
                            // site are not.
                            LET freeSites = (
                                FOR l IN {LINK_REFS}
                                    FILTER l._to == ref._to AND l.kind == 'LIVES_AT' AND l.dependent != true
                                    LET t = DOCUMENT(l._from)
                                    FILTER t != null AND t.orgId == @org AND {_eligible("t")}
                                    COLLECT site = NOT_NULL(l.origin, '')
                                    LIMIT 2
                                    RETURN site)
                            LET free = FIRST(
                                FOR l IN {LINK_REFS}
                                    FILTER l._to == ref._to AND l.kind == 'LIVES_AT' AND l.dependent != true
                                    LET t = DOCUMENT(l._from)
                                    FILTER t != null AND t.orgId == @org AND {_eligible("t")}
                                    SORT t._key LIMIT 1
                                    RETURN t._key)
                            LET best = ref.matchedBy == 'key'
                                ? (own != null ? own : (LENGTH(freeSites) == 1 ? free : null))
                                : first
                            FILTER best != null AND best != g.id
                            COLLECT target = best, relation = ref.relation INTO by
                            RETURN {{target, relation, matchedBy: MIN(by[*].ref.matchedBy)}}
                    )
                    LET have = (
                        FOR e IN {RECORD_LINKS}
                            FILTER e._from == h
                            RETURN {{_key: e._key, target: PARSE_IDENTIFIER(e._to).key, relation: e.relationshipType,
                                     matchedBy: e.matchedBy}}
                    )
                    LET stale = (FOR e IN have FILTER e.matchedBy IN @address
                        FILTER LENGTH(FOR w IN wanted FILTER w.target == e.target AND w.relation == e.relation RETURN 1) == 0
                        RETURN e._key)
                    LET fresh = (FOR w IN wanted
                        FILTER LENGTH(FOR e IN have FILTER e.target == w.target AND e.relation == w.relation RETURN 1) == 0
                        FILTER DOCUMENT('{RECORDS}', w.target) != null
                        RETURN w)
                    RETURN {{id: g.id, token: g.token, stale, fresh, work: st.work,
                             keeps: LENGTH(wanted) > 0 OR LENGTH(FOR e IN have FILTER e.matchedBy IN @address
                                 FILTER e._key NOT IN stale RETURN 1) > 0
                             OR LENGTH(FOR ref IN {LINK_REFS} FILTER ref._from == h AND ref.kind == 'REFERS_TO'
                                 LIMIT 1 RETURN 1) > 0}}
                """, {"locked": locked, "org": org_id, "address": _ADDRESS_MATCHED}, txn)
            now = get_epoch_timestamp_in_ms()
            await self._aql(f"""
                FOR p IN @plan FOR k IN p.stale REMOVE {{_key: k}} IN {RECORD_LINKS}
                """, {"plan": plan}, txn)
            await self._aql(f"""
                FOR p IN @plan FOR w IN p.fresh
                    INSERT {{_from: CONCAT('{RECORDS}/', p.id), _to: CONCAT('{RECORDS}/', w.target),
                             relationshipType: w.relation, constraintName: '', matchedBy: w.matchedBy,
                             createdAtTimestamp: @now, updatedAtTimestamp: @now}} INTO {RECORD_LINKS}
                """, {"plan": plan, "now": now}, txn)
            cleared = [p for p in plan if p["work"] is not None and p["token"] is not None and p["work"] == p["token"]]
            gone = [p["id"] for p in plan
                    if (p["work"] is None or p in cleared) and not p["keeps"]]
            await self._aql(f"""
                FOR id IN @ids UPDATE {{_key: id}} WITH {{work: null, workAt: null}} IN {LINK_STATES}
                    OPTIONS {{keepNull: false}}
                """, {"ids": [p["id"] for p in cleared if p["id"] not in gone]}, txn)
            await self._aql(f"""
                FOR id IN @ids REMOVE {{_key: id}} IN {LINK_STATES}
                """, {"ids": gone}, txn)
            return {"locked": len(locked), "written": sum(len(p["fresh"]) for p in plan),
                    "removed": sum(len(p["stale"]) for p in plan), "cleared": len(cleared)}

        return await self._link_unit(body, transaction)

    async def link_referrers(
        self, org_id: str, key: str, after: str | None, limit: int, transaction: str | None = None,
    ) -> list[str]:
        rows = await self._aql(f"""
            FOR e IN {LINK_REFS}
                FILTER e._to == CONCAT('{LINK_KEYS}/', @key) AND e.kind == 'REFERS_TO' AND e.orgId == @org
                LET id = PARSE_IDENTIFIER(e._from).key
                FILTER @after == null OR id > @after
                COLLECT holder = id
                SORT holder
                LIMIT @limit
                RETURN holder
            """, {"key": key, "org": org_id, "after": after, "limit": limit}, transaction)
        return [r for r in rows if r]

    async def link_key_states(self, org_id: str, keys: list[str], transaction: str | None = None) -> dict[str, dict]:
        if not keys:
            return {}
        rows = await self._aql(f"""
            FOR k IN @keys LET d = DOCUMENT('{LINK_KEYS}', k) FILTER d != null AND d.orgId == @org
                RETURN {{key: d._key, token: d.token, cursor: d.cursor}}
            """, {"keys": list(keys), "org": org_id}, transaction)
        return {r["key"]: {"token": r.get("token"), "cursor": r.get("cursor")} for r in rows}

    async def finish_key_probe(
        self, org_id: str, key: str, token: str | None, cursor: str | None, transaction: str | None = None,
    ) -> bool:
        async def body(txn: str) -> bool:
            done = await self._aql(f"""
                LET d = DOCUMENT('{LINK_KEYS}', @key)
                FILTER d != null AND d.orgId == @org AND d.token == @token
                UPDATE d WITH (@cursor == null ? {{token: null, tokenAt: null, cursor: null}} : {{cursor: @cursor}})
                    IN {LINK_KEYS} OPTIONS {{keepNull: true}}
                RETURN 1
                """, {"key": key, "org": org_id, "token": token, "cursor": cursor}, txn)
            if done:
                await self._aql(f"""
                    FOR e IN {LINK_REFS}
                        FILTER e._to == CONCAT('{LINK_KEYS}/', @key) AND e.kind == 'LIVES_AT'
                        UPDATE PARSE_IDENTIFIER(e._from).key WITH {{linksJoinPending: @pending}} IN {RECORDS}
                            OPTIONS {{keepNull: false}}
                    """, {"key": key, "pending": True if cursor is not None else None}, txn)
            return bool(done)

        return await self._link_unit(body, transaction)

    async def owed_link_holders(self, before_ms: int, limit: int) -> list[OwedLinkHolder]:
        rows = await self._aql(f"""
            FOR s IN {LINK_STATES} FILTER s.workAt != null AND s.workAt <= @before AND s.work != null
                SORT s.workAt, s._key LIMIT @limit
                RETURN [s.orgId, s._key, s.work, s.workAt]
            """, {"before": before_ms, "limit": limit}, None)
        return [OwedLinkHolder.of(*row) for row in rows]

    async def owed_link_keys(self, before_ms: int, limit: int) -> list[OwedLinkKey]:
        rows = await self._aql(f"""
            FOR k IN {LINK_KEYS} FILTER k.token != null AND ((k.tokenAt != null AND k.tokenAt <= @before) OR k.cursor != null)
                SORT k.tokenAt, k._key LIMIT @limit
                RETURN [k.orgId, k._key, k.token, k.cursor, k.tokenAt]
            """, {"before": before_ms, "limit": limit}, None)
        return [OwedLinkKey.of(*row) for row in rows]

    async def link_backfill_page(self, org_id: str, after: str | None, limit: int) -> list[dict]:
        return await self._aql(f"""
            FOR r IN {RECORDS} FILTER r.orgId == @org AND (@after == null OR r._key > @after)
                SORT r._key LIMIT @limit
                {_backfill_row()}
            """, {"org": org_id, "after": after, "limit": limit, "holder_urls": LINK_BACKFILL_HOLDER_URLS}, None)

    async def link_catchup_page(self, org_id: str, connector_id: str, since: int | float, after_id: str,
                                limit: int) -> list[dict]:
        # The filters and the sort are the record change index's ``(connectorId, updatedAtTimestamp)``.
        return await self._aql(f"""
            FOR r IN {RECORDS}
                FILTER r.connectorId == @connector AND r.updatedAtTimestamp >= @since
                FILTER r.updatedAtTimestamp > @since OR r._key > @after
                FILTER r.orgId == @org
                SORT r.updatedAtTimestamp, r._key LIMIT @limit
                {_backfill_row("updatedAtTimestamp: r.updatedAtTimestamp")}
            """, {"org": org_id, "connector": connector_id, "since": since, "after": after_id, "limit": limit,
                  "holder_urls": LINK_BACKFILL_HOLDER_URLS}, None)
