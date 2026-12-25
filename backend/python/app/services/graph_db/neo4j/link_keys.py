"""Link keys on Neo4j: the statements that link records of different connectors the same whatever order they are saved in.

A record refers to key nodes (``REFERS_TO``) and lives at key nodes (``LIVES_AT`` while it is eligible as a target,
``LIVED_AT`` while it is in the trash). A ``LINKED_TO`` edge (``RECORD_LINK`` with ``matchedBy``) is derived from the
two after the commit, under the holder's ``LinkState`` lock. Each method is one statement, so it is atomic with or
without an explicit transaction around it.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.services.graph_db.common.link_marks import (
    LINK_BACKFILL_HOLDER_URLS,
    OwedLinkHolder,
    OwedLinkKey,
    note_tokened_keys,
)
from app.services.graph_db.common.record_visibility import cypher_live_record
from app.utils.time_conversion import get_epoch_timestamp_in_ms

LINK_KEY_LABEL = "LinkKey"
LINK_STATE_LABEL = "LinkState"
_ADDRESS_MATCHED = ["url", "key"]
# Written and removed at the start of a probe's finish to take the key's write lock before it reads the token.
_PROBE_LOCK = "probeLock"
# Written and removed on a record before a conditional link write reads the digest it expects.
_DIGEST_LOCK = "linkDigestLock"

# The unique ids come with the node registry's constraints; the lanes seek owed work by its age.
LINK_KEY_SCHEMA = (
    f"CREATE INDEX linkkey_token_at IF NOT EXISTS FOR (n:{LINK_KEY_LABEL}) ON (n.tokenAt)",
    f"CREATE INDEX linkkey_cursor IF NOT EXISTS FOR (n:{LINK_KEY_LABEL}) ON (n.cursor)",
    f"CREATE INDEX linkstate_work_at IF NOT EXISTS FOR (n:{LINK_STATE_LABEL}) ON (n.workAt)",
)


def _link_eligible(var: str) -> str:
    """A record that may be a link target: live, not a placeholder, not a ``LINK`` record."""
    return (f"({cypher_live_record(var)} AND coalesce({var}.isPlaceholder, false) = false "
            f"AND coalesce({var}.recordType, '') <> 'LINK')")


def _tokened(var: str) -> str:
    """Every token write clears the cursor: a probe that started before it pages from the start again."""
    return f"{var}.token = $token, {var}.tokenAt = $now, {var}.cursor = null"


def link_mark_params() -> dict[str, Any]:
    """The parameters the fragments below read: a fresh token and the time it was set."""
    return {"link_token": uuid.uuid4().hex, "link_now": get_epoch_timestamp_in_ms()}


def eligibility_moves(records_var: str, *, live: bool) -> str:
    """A subquery that moves the key edges of the records in the list ``records_var`` for a soft delete (``live``
    false: ``LIVES_AT`` to ``LIVED_AT``) or a restore (back, for a record stored eligible), keeping their properties,
    and sets a token on each key whose ``LIVES_AT`` changed. One row out per row in; ``linkTokened`` holds the
    ``[orgId, key]`` pairs given a token. An eligibility writer appends it to its own statement, after its write, with
    ``link_mark_params()``."""
    src, dst = ("LIVED_AT", "LIVES_AT") if live else ("LIVES_AT", "LIVED_AT")
    gate = f"WHERE {_link_eligible('link_r')}" if live else ""
    return f"""
    CALL ({records_var}) {{
        UNWIND {records_var} AS link_r
        MATCH (link_r)-[old:{src}]->(link_k:{LINK_KEY_LABEL})
        {gate}
        WITH link_r, old, link_k ORDER BY link_k.id
        CREATE (link_r)-[moved:{dst}]->(link_k)
        SET moved = properties(old), link_k.token = $link_token, link_k.tokenAt = $link_now, link_k.cursor = null
        DELETE old
        RETURN collect(DISTINCT [link_k.orgId, link_k.id]) AS linkTokened
    }}"""


def hard_delete_marks(records_var: str) -> str:
    """A subquery a hard delete runs before it removes the records in the list ``records_var``: a token on each key
    they live at, and their link state objects removed (their key edges and references go with the records). One row
    out per row in; ``linkTokened`` as for ``eligibility_moves``."""
    return f"""
    CALL ({records_var}) {{
        UNWIND {records_var} AS link_r
        OPTIONAL MATCH (link_st:{LINK_STATE_LABEL} {{id: link_r.id}})
        DETACH DELETE link_st
    }}
    CALL ({records_var}) {{
        UNWIND {records_var} AS link_r
        MATCH (link_r)-[:LIVES_AT]->(link_k:{LINK_KEY_LABEL})
        WITH DISTINCT link_k ORDER BY link_k.id
        SET link_k.token = $link_token, link_k.tokenAt = $link_now, link_k.cursor = null
        RETURN collect([link_k.orgId, link_k.id]) AS linkTokened
    }}"""


def note_marked(rows: list[dict] | None, column: str = "linkTokened") -> None:
    """Hand the keys a write gave a token to the transaction collecting link work."""
    by_org: dict[str, list[str]] = {}
    for row in rows or []:
        for pair in row.get(column) or []:
            if pair and pair[0] and pair[1]:
                by_org.setdefault(pair[0], []).append(pair[1])
    for org_id, keys in by_org.items():
        note_tokened_keys(org_id, keys)


# A backfill or catch-up page, each row of ``r`` from its holder when it is a ``LINK`` record. Statements are literal
# text (no formatting, no joins), so the two pages repeat the row: test_link_page_statements pins that they agree.
_BACKFILL_PAGE = """
            MATCH (r:Record) WHERE r.orgId = $org_id AND ($after IS NULL OR r.id > $after)
            WITH r ORDER BY r.id LIMIT $limit
            OPTIONAL CALL (r) {
                WITH r WHERE r.recordType = 'LINK'
                MATCH (h:Record)-[p:NODE_RELATION]->(r)
                WHERE p.relationshipType = 'PARENT_CHILD' AND h.orgId = $org_id
                WITH h ORDER BY h.id LIMIT 1
                RETURN h.id AS holderId, h.linkRefsDigest AS holderRefsDigest,
                       CASE WHEN h.linkRefsDigest IS NULL THEN COLLECT {
                           MATCH (h)-[c:NODE_RELATION]->(l:Record)
                           WHERE c.relationshipType = 'PARENT_CHILD' AND l.recordType = 'LINK' AND l.orgId = $org_id
                             AND l.webUrl IS NOT NULL
                             AND (coalesce(l.isDeleted, false) <> true
                                  OR (h.isDeleted = true AND l.deleteBatchId IS NOT NULL
                                      AND l.deleteBatchId = h.deleteBatchId))
                           RETURN l.webUrl ORDER BY l.id LIMIT $holder_urls
                       } ELSE [] END AS holderUrls
            }
            RETURN r.id AS id, r.webUrl AS webUrl, r.recordType AS recordType,
                   r.isDependentNode AS isDependentNode, r.isPlaceholder AS isPlaceholder, r.isDeleted AS isDeleted,
                   r.linkKeysDigest AS linkKeysDigest, r.linkRefsDigest AS linkRefsDigest,
                   holderId, holderRefsDigest, holderUrls
            ORDER BY r.id
"""
_CATCH_UP_PAGE = """
            MATCH (r:Record)
            WHERE r.connectorId = $connector_id AND r.updatedAtTimestamp >= $since
              AND (r.updatedAtTimestamp > $since OR r.id > $after_id) AND r.orgId = $org_id
            WITH r ORDER BY r.updatedAtTimestamp, r.id LIMIT $limit
            OPTIONAL CALL (r) {
                WITH r WHERE r.recordType = 'LINK'
                MATCH (h:Record)-[p:NODE_RELATION]->(r)
                WHERE p.relationshipType = 'PARENT_CHILD' AND h.orgId = $org_id
                WITH h ORDER BY h.id LIMIT 1
                RETURN h.id AS holderId, h.linkRefsDigest AS holderRefsDigest,
                       CASE WHEN h.linkRefsDigest IS NULL THEN COLLECT {
                           MATCH (h)-[c:NODE_RELATION]->(l:Record)
                           WHERE c.relationshipType = 'PARENT_CHILD' AND l.recordType = 'LINK' AND l.orgId = $org_id
                             AND l.webUrl IS NOT NULL
                             AND (coalesce(l.isDeleted, false) <> true
                                  OR (h.isDeleted = true AND l.deleteBatchId IS NOT NULL
                                      AND l.deleteBatchId = h.deleteBatchId))
                           RETURN l.webUrl ORDER BY l.id LIMIT $holder_urls
                       } ELSE [] END AS holderUrls
            }
            RETURN r.id AS id, r.webUrl AS webUrl, r.recordType AS recordType,
                   r.isDependentNode AS isDependentNode, r.isPlaceholder AS isPlaceholder, r.isDeleted AS isDeleted,
                   r.linkKeysDigest AS linkKeysDigest, r.linkRefsDigest AS linkRefsDigest,
                   holderId, holderRefsDigest, holderUrls, r.updatedAtTimestamp AS updatedAtTimestamp
            ORDER BY r.updatedAtTimestamp, r.id
"""


class Neo4jLinkKeysMixin:
    client: Any

    async def replace_record_refs(
        self, org_id: str, rows: list[dict], token: str, now_ms: int, transaction: str | None = None,
    ) -> list[str]:
        if not rows:
            return []
        keys = sorted({ref["key"] for row in rows for ref in row["refs"]})
        query = f"""
        CALL () {{
            UNWIND $keys AS key
            MERGE (k:{LINK_KEY_LABEL} {{id: key}}) ON CREATE SET k.orgId = $org_id
        }}
        UNWIND $rows AS row
        MATCH (h:Record {{id: row.id}}) WHERE h.orgId = $org_id
        SET h.{_DIGEST_LOCK} = true
        REMOVE h.{_DIGEST_LOCK}
        WITH h, row WHERE CASE WHEN row.expect IS NULL THEN coalesce(h.linkRefsDigest, '') <> row.digest
                               ELSE coalesce(h.linkRefsDigest, '') = coalesce(row.expect.digest, '') END
        SET h.linkRefsDigest = row.digest
        WITH h, row
        CALL (h, row) {{
            MATCH (h)-[e:REFERS_TO]->(:{LINK_KEY_LABEL}) WHERE e.part = row.part
            DELETE e
        }}
        CALL (h, row) {{
            UNWIND row.refs AS ref
            MATCH (k:{LINK_KEY_LABEL} {{id: ref.key}})
            CREATE (h)-[:REFERS_TO {{relation: ref.relation, matchedBy: ref.matchedBy, part: row.part}}]->(k)
        }}
        OPTIONAL MATCH (s:{LINK_STATE_LABEL} {{id: h.id}})
        WITH h, row, s WHERE s IS NOT NULL OR size(row.refs) > 0 OR coalesce(row.ensureState, false)
        MERGE (st:{LINK_STATE_LABEL} {{id: h.id}}) ON CREATE SET st.orgId = $org_id, st.rev = 0
        SET st.work = $token, st.workAt = $now
        RETURN st.id AS id
        """
        result = await self.client.execute_query(
            query, parameters={"org_id": org_id, "keys": keys, "token": token, "now": now_ms,
                               "rows": sorted(rows, key=lambda r: r["id"])},
            txn_id=transaction, plain=True,
        )
        return [r["id"] for r in result or []]

    async def attach_link_keys(
        self, org_id: str, rows: list[dict], token: str, now_ms: int, transaction: str | None = None,
    ) -> dict[str, list[str]]:
        if not rows:
            return {"keys": [], "holders": []}
        prepared = [
            {**row, "keys": sorted(row["keys"], key=lambda k: k["key"]), "dependent": bool(row.get("dependent"))}
            for row in sorted(rows, key=lambda r: r["id"])
        ]
        query = f"""
        UNWIND $rows AS row
        MATCH (r:Record {{id: row.id}}) WHERE r.orgId = $org_id
        SET r.{_DIGEST_LOCK} = true
        REMOVE r.{_DIGEST_LOCK}
        WITH r, row, row.expect IS NULL AND coalesce(r.linkKeysDigest, '') = row.digest AS unchanged
        WHERE row.expect IS NULL OR coalesce(r.linkKeysDigest, '') = coalesce(row.expect.digest, '')
        FOREACH (_ IN CASE WHEN unchanged THEN [] ELSE [1] END | SET r.linkKeysDigest = row.digest)
        WITH r, row, unchanged, CASE
            WHEN {_link_eligible("r")} THEN 'LIVES_AT'
            WHEN r.isDeleted = true AND coalesce(r.isPlaceholder, false) = false THEN 'LIVED_AT'
            ELSE null END AS kind
        WITH r, row, unchanged, kind, CASE WHEN kind IS NULL OR unchanged THEN [] ELSE row.keys END AS wanted
        CALL (r, row, unchanged, kind, wanted) {{
            OPTIONAL MATCH (r)-[e:LIVES_AT|LIVED_AT]->(k:{LINK_KEY_LABEL}) WHERE NOT unchanged
            WITH e, k, type(e) AS was, [w IN wanted WHERE w.key = k.id][0] AS w
            WITH e, k, was WHERE e IS NOT NULL AND NOT (
                w IS NOT NULL AND was = kind AND coalesce(e.origin, '') = coalesce(w.origin, '')
                AND coalesce(e.dependent, false) = row.dependent)
            ORDER BY k.id
            DELETE e
            WITH k, was
            CALL (k, was) {{ WITH k WHERE was = 'LIVES_AT' SET {_tokened("k")} }}
            RETURN collect(CASE WHEN was = 'LIVES_AT' THEN k.id END) AS gone, count(k) AS removed
        }}
        CALL (r, row, kind, wanted) {{
            UNWIND wanted AS w
            WITH r, row, kind, w ORDER BY w.key
            WHERE NOT EXISTS {{ MATCH (r)-[:LIVES_AT|LIVED_AT]->(:{LINK_KEY_LABEL} {{id: w.key}}) }}
            MERGE (k:{LINK_KEY_LABEL} {{id: w.key}}) ON CREATE SET k.orgId = $org_id
            FOREACH (_ IN CASE WHEN kind = 'LIVES_AT' THEN [1] ELSE [] END |
                CREATE (r)-[:LIVES_AT {{origin: w.origin, dependent: row.dependent}}]->(k)
                SET {_tokened("k")})
            FOREACH (_ IN CASE WHEN kind = 'LIVED_AT' THEN [1] ELSE [] END |
                CREATE (r)-[:LIVED_AT {{origin: w.origin, dependent: row.dependent}}]->(k))
            RETURN collect(CASE WHEN kind = 'LIVES_AT' THEN k.id END) AS added, count(k) AS created
        }}
        OPTIONAL MATCH (s:{LINK_STATE_LABEL} {{id: r.id}})
        OPTIONAL CALL (s, row, removed, created) {{
            WITH s WHERE s IS NOT NULL
              AND (removed + created > 0 OR coalesce(s.origin, '') <> coalesce(row.origin, ''))
            SET s.origin = row.origin, s.work = $token, s.workAt = $now
            RETURN s.id AS worked
        }}
        RETURN gone + added AS keys, worked
        """
        result = await self.client.execute_query(
            query, parameters={"org_id": org_id, "rows": prepared, "token": token, "now": now_ms},
            txn_id=transaction, plain=True,
        )
        keys: set[str] = set()
        holders: list[str] = []
        for row in result or []:
            keys.update(k for k in row.get("keys") or [] if k)
            if row.get("worked"):
                holders.append(row["worked"])
        return {"keys": sorted(keys), "holders": holders}

    async def set_link_eligibility(
        self, org_id: str, record_ids: list[str], token: str, now_ms: int, *, live: bool,
        transaction: str | None = None,
    ) -> list[str]:
        if not record_ids:
            return []
        query = f"""
        UNWIND $ids AS rid
        MATCH (r:Record {{id: rid}}) WHERE r.orgId = $org_id
        WITH collect(r) AS records
        {eligibility_moves("records", live=live)}
        RETURN [pair IN linkTokened | pair[1]] AS keys
        """
        result = await self.client.execute_query(
            query, parameters={"org_id": org_id, "ids": sorted(set(record_ids)), "link_token": token,
                               "link_now": now_ms},
            txn_id=transaction, plain=True,
        )
        return sorted({k for row in result or [] for k in row.get("keys") or []})

    async def materialise_links(
        self, org_id: str, holders: dict[str, str | None], transaction: str | None = None,
    ) -> dict[str, int]:
        if not holders:
            return {"locked": 0, "written": 0, "removed": 0, "cleared": 0}
        tokens = [{"id": hid, "token": tok} for hid, tok in sorted(holders.items())]
        # The lock writes come first and the collect makes them all happen before any read below: a read taken
        # before the lock could miss a save that committed while this waited for it.
        query = f"""
        UNWIND $holders AS given
        MATCH (s:{LINK_STATE_LABEL} {{id: given.id}}) WHERE s.orgId = $org_id
        WITH s, given ORDER BY s.id
        SET s.rev = coalesce(s.rev, 0) + 1
        WITH collect({{s: s, token: given.token}}) AS locked
        UNWIND locked AS item
        WITH item.s AS s, item.token AS token
        OPTIONAL MATCH (h:Record {{id: s.id}}) WHERE h.orgId = $org_id
        CALL (s, h) {{
            OPTIONAL MATCH (h)-[ref:REFERS_TO]->(k:{LINK_KEY_LABEL})
            WITH s, h, ref, k WHERE ref IS NOT NULL
            WITH s, h, ref, k,
                COLLECT {{
                    MATCH (k)<-[l:LIVES_AT]-(t:Record)
                    WHERE t.orgId = $org_id AND {_link_eligible("t")}
                    RETURN t.id ORDER BY coalesce(l.dependent, false), t.id LIMIT 2
                }} AS byAddress,
                COLLECT {{
                    MATCH (k)<-[l:LIVES_AT]-(t:Record)
                    WHERE t.orgId = $org_id AND {_link_eligible("t")} AND coalesce(l.dependent, false) = false
                      AND s.origin IS NOT NULL AND l.origin = s.origin
                    RETURN t.id ORDER BY t.id LIMIT 1
                }} AS own,
                COLLECT {{
                    MATCH (k)<-[l:LIVES_AT]-(t:Record)
                    WHERE t.orgId = $org_id AND {_link_eligible("t")} AND coalesce(l.dependent, false) = false
                    RETURN DISTINCT coalesce(l.origin, '') AS site LIMIT 2
                }} AS freeSites,
                COLLECT {{
                    MATCH (k)<-[l:LIVES_AT]-(t:Record)
                    WHERE t.orgId = $org_id AND {_link_eligible("t")} AND coalesce(l.dependent, false) = false
                    RETURN t.id ORDER BY t.id LIMIT 1
                }} AS free
            // A bare key is ambiguous when two sites have it; two copies of the issue on one site are not.
            WITH ref, CASE
                WHEN ref.matchedBy = 'key' THEN CASE
                    WHEN size(own) > 0 THEN own[0]
                    WHEN size(freeSites) = 1 THEN free[0]
                    ELSE null END
                ELSE byAddress[0] END AS best, h
            WITH ref, best WHERE best IS NOT NULL AND best <> h.id
            WITH best AS target, ref.relation AS relation, min(ref.matchedBy) AS matchedBy
            RETURN collect({{target: target, relation: relation, matchedBy: matchedBy}}) AS wanted
        }}
        CALL (h, wanted) {{
            OPTIONAL MATCH (h)-[e:RECORD_LINK]->(t:Record)
            WHERE e.matchedBy IN $address_matched
              AND NOT {{target: t.id, relation: e.relationshipType}} IN
                  [w IN wanted | {{target: w.target, relation: w.relation}}]
            DELETE e
            RETURN count(e) AS removed
        }}
        CALL (h, wanted) {{
            UNWIND wanted AS w
            MATCH (t:Record {{id: w.target}}) WHERE t.orgId = $org_id
            WITH h, t, w WHERE NOT EXISTS {{
                MATCH (h)-[x:RECORD_LINK]->(t) WHERE x.relationshipType = w.relation
            }}
            CREATE (h)-[:RECORD_LINK {{relationshipType: w.relation, constraintName: '', matchedBy: w.matchedBy,
                                       createdAtTimestamp: $now, updatedAtTimestamp: $now}}]->(t)
            RETURN count(*) AS written
        }}
        WITH s, h, token, removed, written,
             s.work IS NOT NULL AND token IS NOT NULL AND s.work = token AS clears
        SET s.work = CASE WHEN clears THEN null ELSE s.work END,
            s.workAt = CASE WHEN clears THEN null ELSE s.workAt END
        WITH s, removed, written, clears,
             s.work IS NULL AND NOT EXISTS {{ MATCH (:Record {{id: s.id}})-[:REFERS_TO]->() }}
             AND NOT EXISTS {{ MATCH (:Record {{id: s.id}})-[x:RECORD_LINK]->() WHERE x.matchedBy IN $address_matched }}
             AS gone
        CALL (s, gone) {{ WITH s WHERE gone DELETE s }}
        RETURN count(*) AS locked, sum(written) AS written, sum(removed) AS removed,
               sum(CASE WHEN clears THEN 1 ELSE 0 END) AS cleared
        """
        result = await self.client.execute_query(
            query, parameters={"org_id": org_id, "holders": tokens, "address_matched": _ADDRESS_MATCHED,
                               "now": get_epoch_timestamp_in_ms()},
            txn_id=transaction, plain=True,
        )
        row = (result or [{}])[0]
        return {name: int(row.get(name) or 0) for name in ("locked", "written", "removed", "cleared")}

    async def link_referrers(
        self, org_id: str, key: str, after: str | None, limit: int, transaction: str | None = None,
    ) -> list[str]:
        result = await self.client.execute_query(
            f"""
            MATCH (k:{LINK_KEY_LABEL} {{id: $key}})<-[:REFERS_TO]-(h:Record)
            WHERE h.orgId = $org_id AND ($after IS NULL OR h.id > $after)
            RETURN DISTINCT h.id AS id ORDER BY id LIMIT $limit
            """,
            parameters={"org_id": org_id, "key": key, "after": after, "limit": limit},
            txn_id=transaction, plain=True,
        )
        return [r["id"] for r in result or []]

    async def link_key_states(self, org_id: str, keys: list[str], transaction: str | None = None) -> dict[str, dict]:
        if not keys:
            return {}
        result = await self.client.execute_query(
            f"""
            UNWIND $keys AS key
            MATCH (k:{LINK_KEY_LABEL} {{id: key}}) WHERE k.orgId = $org_id
            RETURN k.id AS key, k.token AS token, k.cursor AS cursor
            """,
            parameters={"org_id": org_id, "keys": list(keys)}, txn_id=transaction, plain=True,
        )
        return {r["key"]: {"token": r.get("token"), "cursor": r.get("cursor")} for r in result or []}

    async def finish_key_probe(
        self, org_id: str, key: str, token: str | None, cursor: str | None, transaction: str | None = None,
    ) -> bool:
        result = await self.client.execute_query(
            f"""
            MATCH (k:{LINK_KEY_LABEL} {{id: $key}}) WHERE k.orgId = $org_id
            // The write lock first: a token compared before it would miss one a soft delete committed while this
            // waited for the lock, and clear it.
            SET k.{_PROBE_LOCK} = true
            REMOVE k.{_PROBE_LOCK}
            WITH k WHERE k.token = $token OR (k.token IS NULL AND $token IS NULL)
            SET k.cursor = $cursor,
                k.token = CASE WHEN $cursor IS NULL THEN null ELSE k.token END,
                k.tokenAt = CASE WHEN $cursor IS NULL THEN null ELSE k.tokenAt END
            WITH k
            CALL (k) {{
                OPTIONAL MATCH (k)<-[:LIVES_AT]-(t:Record) WHERE t.orgId = $org_id
                WITH t WHERE t IS NOT NULL
                SET t.linksJoinPending = CASE WHEN $cursor IS NULL THEN null ELSE true END
            }}
            RETURN k.id AS key
            """,
            parameters={"org_id": org_id, "key": key, "token": token, "cursor": cursor},
            txn_id=transaction, plain=True,
        )
        return bool(result)

    async def owed_link_holders(self, before_ms: int, limit: int) -> list[OwedLinkHolder]:
        result = await self.client.execute_query(
            f"""
            MATCH (s:{LINK_STATE_LABEL}) WHERE s.workAt <= $before AND s.work IS NOT NULL
            RETURN [s.orgId, s.id, s.work, s.workAt] AS owed ORDER BY s.workAt, s.id LIMIT $limit
            """,
            parameters={"before": before_ms, "limit": limit}, plain=True,
        )
        return [OwedLinkHolder.of(*row.get("owed")) for row in result or []]

    async def owed_link_keys(self, before_ms: int, limit: int) -> list[OwedLinkKey]:
        result = await self.client.execute_query(
            f"""
            CALL () {{
                MATCH (k:{LINK_KEY_LABEL}) WHERE k.tokenAt <= $before AND k.token IS NOT NULL RETURN k
                UNION
                MATCH (k:{LINK_KEY_LABEL}) WHERE k.cursor IS NOT NULL AND k.token IS NOT NULL RETURN k
            }}
            RETURN [k.orgId, k.id, k.token, k.cursor, k.tokenAt] AS owed
            ORDER BY k.tokenAt, k.id LIMIT $limit
            """,
            parameters={"before": before_ms, "limit": limit}, plain=True,
        )
        return [OwedLinkKey.of(*row.get("owed")) for row in result or []]

    async def link_backfill_page(self, org_id: str, after: str | None, limit: int) -> list[dict]:
        result = await self.client.execute_query(
            _BACKFILL_PAGE,
            parameters={"org_id": org_id, "after": after, "limit": limit, "holder_urls": LINK_BACKFILL_HOLDER_URLS},
            plain=True,
        )
        return list(result or [])

    async def link_catchup_page(self, org_id: str, connector_id: str, since: int | float, after_id: str,
                                limit: int) -> list[dict]:
        result = await self.client.execute_query(
            _CATCH_UP_PAGE,
            parameters={"org_id": org_id, "connector_id": connector_id, "since": since, "after_id": after_id,
                        "limit": limit, "holder_urls": LINK_BACKFILL_HOLDER_URLS},
            plain=True,
        )
        return list(result or [])

