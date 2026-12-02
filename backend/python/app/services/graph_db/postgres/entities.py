"""Named entities, their value mentions and persist-retry markers: the writes and the sweep.

The answers are those of ``Neo4jProvider`` (``app.modules.named_entities.graph_ops``). A node is a ``graph.nodes`` row of ``namedEntities``,
``valueMentions`` or ``namedEntityPersistRetries`` in the ambient org, a mention an edge ``mentionsEntity`` from a record. An org argument is only
ever the ambient org: every statement also matches it on the document's ``orgId``, so any other org reads and changes nothing. There is no foreign
key between an edge and a node, so a mention can outlive its entity; ``delete_dangling_named_entity_mentions`` removes it.
Every statement is a literal with bound parameters.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import OrgMismatch, current_org_id
from app.modules.named_entities import graph_ops as _ne_graph_ops
from app.modules.named_entities.graph_ops import (
    PERSIST_RETRY_BASE_MS,
    PERSIST_RETRY_MAX_MS,
)
from app.modules.named_entities.keys import value_mention_key
from app.services.graph_db.postgres.base import (
    _VALIDATOR,
    MENTIONS_BOUND,
    PgBase,
    _doc,
    _j,
    _node,
)
from app.services.graph_db.taxonomy import MAX_MERGE_REDIRECT_HOPS
from app.utils.time_conversion import get_epoch_timestamp_in_ms

_MOVE_MENTIONS_BATCH = 5000
_NE_COLL = CollectionNames.NAMED_ENTITIES.value
_ORGS_COLL = CollectionNames.ORGS.value
_SAME_AS_COLL = CollectionNames.SAME_AS.value

if TYPE_CHECKING:
    from app.core.db import Tx

_NE = CollectionNames.NAMED_ENTITIES.value
_VALUES = CollectionNames.VALUE_MENTIONS.value
_RETRIES = CollectionNames.NAMED_ENTITY_PERSIST_RETRIES.value
_ALIAS_CAP = 20
_ORG = "orgId"


def _own(docs: list[dict], org: str) -> None:
    """A document of another org is not written into this one."""
    if any(d.get(_ORG) != org for d in docs):
        raise OrgMismatch("a document names an org other than the ambient org")


def _marker(org: str, org_id: str, record_id: str, **fields: object) -> dict:
    """A persist-retry marker for validation; the statements set the same fields."""
    now = get_epoch_timestamp_in_ms()
    marker = {"orgId": org_id, "recordId": record_id, "attempts": 0, "dueAt": now, "createdAtTimestamp": now, "updatedAtTimestamp": now, **fields}
    if org_id != org:      # a marker of another org would never be worked: the sweep runs it in the org it names
        raise OrgMismatch("the org argument differs from the ambient org")
    return marker


class EntityMixin(PgBase):
    def is_named_entity_write_retryable(self, error: BaseException) -> bool:
        return self.is_write_conflict(error)

    # ---- nodes -------------------------------------------------------------------------------------------------
    async def create_named_entities_if_absent(self, nodes: list[dict]) -> None:
        """Create the nodes that are absent and leave the others as they are, except that an orphan mark is taken off (a writer about to link a
        node takes it back, and the sweep's delete re-checks the mark under the row lock). The whole batch is checked first."""
        org = current_org_id()
        if not nodes:
            return
        docs = [_node(n, _NE) for n in nodes]
        for d in docs:
            _VALIDATOR.validate_node(_NE, d)
        _own(docs, org)
        # a field set to None is not stored (``n += {x: null}``); a repeated id is created once, from its first document
        batch = {d["id"]: {k: v for k, v in d.items() if v is not None} for d in reversed(docs)}
        payload = _j([{"id": i, "doc": batch[i]} for i in sorted(batch)])
        await self._q(lambda tx: tx.execute("""/* pipeshub:graph.create_named_entities_if_absent */ INSERT INTO graph.nodes AS t (org_id, coll, id, doc)
            SELECT $1, 'namedEntities', x.id, x.doc - 'orphanedAt' FROM jsonb_to_recordset($2::jsonb) AS x(id text, doc jsonb) ORDER BY x.id
            ON CONFLICT (org_id, coll, id) DO UPDATE SET doc = t.doc - 'orphanedAt' WHERE t.doc->>'orphanedAt' IS NOT NULL""", org, payload), None, write=True)

    async def add_named_entity_aliases(self, org_id: str, kind: str, key: str, aliases: list[str], normalized: list[str]) -> None:
        """Union the pairs (display, normalized form) into the node's lists, keyed by the normalized form and capped, in one locked read-modify-write.
        A node of another org or kind is not written."""
        org = current_org_id()
        if not aliases:
            return
        aliases, normalized = aliases[:_ALIAS_CAP], normalized[:_ALIAS_CAP]
        now = get_epoch_timestamp_in_ms()
        _VALIDATOR.validate_node_update(_NE, {"aliases": aliases, "normalizedAliases": normalized, "updatedAtTimestamp": now})

        async def go(tx: Tx) -> None:
            r = await tx.fetchrow("""/* pipeshub:graph.add_named_entity_aliases_lock */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'namedEntities'
                AND id = $2 AND doc->>'orgId' = $3 AND doc->>'kind' = $4 FOR UPDATE""", org, key, org_id, kind)
            if not r:
                return
            doc = _doc(r["doc"])
            shown, forms = list(doc.get("aliases") or []), list(doc.get("normalizedAliases") or [])
            fresh: dict[str, str] = {}
            for a, n in zip(aliases, normalized, strict=False):
                if n not in forms:
                    fresh.setdefault(n, a)
            if not fresh:
                return
            change = {"aliases": (shown + list(fresh.values()))[:_ALIAS_CAP], "normalizedAliases": (forms + list(fresh))[:_ALIAS_CAP], "updatedAtTimestamp": now}
            await tx.execute("/* pipeshub:graph.add_named_entity_aliases */ UPDATE graph.nodes SET doc = doc || $3::jsonb WHERE org_id = $1 AND coll = 'namedEntities' AND id = $2",
                             org, key, _j(change))      # the row is the one just locked, of this org and kind
        await self._q(go, None, write=True)

    async def remove_named_entity_aliases(self, org_id: str, kind: str, key: str, aliases: list[str], normalized: list[str]) -> None:
        """Remove ``normalized`` (and paired ``aliases``) from the node's alias lists under a row lock."""
        org = current_org_id()
        now = get_epoch_timestamp_in_ms()
        raw_aliases = list(aliases or ())
        raw_norm = list(normalized or ())
        if raw_aliases or raw_norm:
            for start in range(0, max(len(raw_aliases), len(raw_norm)), _ALIAS_CAP):
                _VALIDATOR.validate_node_update(
                    _NE,
                    {
                        "aliases": raw_aliases[start : start + _ALIAS_CAP],
                        "normalizedAliases": raw_norm[start : start + _ALIAS_CAP],
                        "updatedAtTimestamp": now,
                    },
                )
        else:
            _VALIDATOR.validate_node_update(_NE, {"aliases": [], "normalizedAliases": [], "updatedAtTimestamp": now})
        drop_norms = {str(n) for n in normalized or () if n}
        drop_displays = {str(a) for a in aliases or () if a}
        if not drop_norms and not drop_displays:
            return

        async def go(tx: Tx) -> None:
            r = await tx.fetchrow("""/* pipeshub:graph.remove_named_entity_aliases_lock */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'namedEntities'
                AND id = $2 AND doc->>'orgId' = $3 AND doc->>'kind' = $4 FOR UPDATE""", org, key, org_id, kind)
            if not r:
                return
            doc = _doc(r["doc"])
            shown, forms = list(doc.get("aliases") or []), list(doc.get("normalizedAliases") or [])
            new_shown: list[str] = []
            new_forms: list[str] = []
            for idx in range(max(len(shown), len(forms))):
                has_a = idx < len(shown)
                has_n = idx < len(forms)
                if (has_a and shown[idx] in drop_displays) or (has_n and forms[idx] in drop_norms):
                    continue
                if has_a:
                    new_shown.append(shown[idx])
                if has_n:
                    new_forms.append(forms[idx])
            if new_shown == shown and new_forms == forms:
                return
            change = {"aliases": new_shown, "normalizedAliases": new_forms, "updatedAtTimestamp": now}
            await tx.execute("/* pipeshub:graph.remove_named_entity_aliases */ UPDATE graph.nodes SET doc = doc || $3::jsonb WHERE org_id = $1 AND coll = 'namedEntities' AND id = $2",
                             org, key, _j(change))
        await self._q(go, None, write=True)

    async def resolve_named_entity_redirects(self, org_id: str, ids: list[str]) -> dict[str, str]:
        """Each id mapped to the node it was finally merged into (itself when it was not merged). A chain stops at a cycle or after the hop cap."""
        org = current_org_id()
        final = dict.fromkeys(ids)
        current = {i: i for i in final}
        visited = {i: {i} for i in current}
        for _ in range(MAX_MERGE_REDIRECT_HOPS if current else 0):
            rows = await self._q(lambda tx, pending=sorted(set(current.values())): tx.fetch("""/* pipeshub:graph.resolve_named_entity_redirects */ SELECT id, doc->>'mergedInto' AS merged
                FROM graph.nodes WHERE org_id = $1 AND coll = 'namedEntities' AND id = ANY($2::text[]) AND doc->>'orgId' = $3 AND doc->>'mergedInto' IS NOT NULL""",
                                                    org, pending, org_id), None)
            hops = {r["id"]: r["merged"] for r in rows}
            moved = False
            for origin, node in current.items():
                target = hops.get(node)
                if target and target not in visited[origin]:
                    visited[origin].add(target)
                    current[origin] = target
                    moved = True
            if not moved:
                break
        return current

    # ---- value mentions ----------------------------------------------------------------------------------------
    async def replace_named_entity_values(self, record_id: str, docs: list[dict], transaction: str | None = None) -> None:
        """Make ``docs`` the record's value rows: each replaced whole, the others of the record removed. Every row is checked first."""
        org = current_org_id()
        for d in docs:
            _VALIDATOR.validate_node(_VALUES, d)
        _own(docs, org)
        if any(d.get("recordId") != record_id for d in docs):      # a row of another record would be written over that record's row of the same id
            raise ValueError("a value row names a record other than the one being replaced")
        await self._q(lambda tx: _replace_values(tx, org, record_id, docs), transaction, write=True)

    async def copy_named_entity_mentions(self, source_key: str, target_key: str) -> int:
        """Give ``target_key`` the mention edges of ``source_key`` (a target of the same org as the edge) and, when the target is a live record of the
        org the source's values name, make the source's values its values. In one transaction. Returns the edges and values copied."""
        org = current_org_id()

        async def go(tx: Tx) -> int:
            found = None
            if 0 < len(source_key) <= 200:      # the vetted read of graph_0007
                found = await tx.fetch("/* pipeshub:graph.value_mentions_by_records */ SELECT doc FROM graph.value_mentions_by_records($1::text[]) ORDER BY node_id", [source_key])
                if len(found) >= MENTIONS_BOUND:      # at its bound the answer may be partial
                    found = None
            if found is None:
                found = await tx.fetch("""/* pipeshub:graph.copy_named_entity_mentions_values */ SELECT doc FROM graph.nodes
                    WHERE org_id = $1 AND coll = 'valueMentions' AND doc->>'recordId' = $2 ORDER BY id""", org, source_key)
            rows = [_doc(r["doc"]) for r in found]
            value_org = next((d[_ORG] for d in rows if d.get(_ORG)), None)
            docs: list[dict] = []
            if value_org and await tx.fetchval("""/* pipeshub:graph.copy_named_entity_mentions_target */ SELECT count(*) FROM graph.nodes WHERE org_id = $1 AND coll = 'records'
                AND id = $2 AND doc->>'orgId' = $3 AND coalesce((doc->>'isDeleted')::boolean, false) = false""", org, target_key, value_org):
                docs = [{**{k: v for k, v in d.items() if k not in ("_key", "_id", "_rev", "id")}, "recordId": target_key,
                         "id": value_mention_key(target_key, str(d.get("kind") or ""), str(d.get("normKey") or ""))} for d in rows if d.get(_ORG) == value_org]
                for d in docs:
                    _VALIDATOR.validate_node(_VALUES, d)
            copied = await tx.fetchval("""/* pipeshub:graph.copy_named_entity_mentions */ WITH c AS (
                INSERT INTO graph.edges AS t (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                SELECT e.org_id, 'mentionsEntity', 'records', $3, 'namedEntities', e.to_id, '', e.doc FROM graph.edges e
                JOIN graph.nodes n ON n.org_id = e.org_id AND n.coll = 'namedEntities' AND n.id = e.to_id
                JOIN graph.nodes d ON d.org_id = e.org_id AND d.coll = 'records' AND d.id = $3 AND d.doc->>'orgId' = e.doc->>'orgId'
                WHERE e.org_id = $1 AND e.coll = 'mentionsEntity' AND e.from_coll = 'records' AND e.from_id = $2 AND e.to_coll = 'namedEntities' ORDER BY e.to_id
                ON CONFLICT (org_id, coll, from_id, from_coll, to_id, to_coll, ekey) DO UPDATE SET doc = t.doc || EXCLUDED.doc RETURNING 1) SELECT count(*) FROM c""",
                                       org, source_key, target_key)
            if docs:
                await _replace_values(tx, org, target_key, docs)
            return int(copied or 0) + len(docs)
        return await self._q(go, None, write=True)

    async def delete_dangling_named_entity_values(self, org_id: str, batch_size: int = 200) -> int:
        """Remove up to ``batch_size`` value rows whose record no longer exists."""
        org = current_org_id()
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.delete_dangling_named_entity_values */ WITH b AS (
            SELECT v.id FROM (SELECT x.org_id, x.id, x.doc->>'recordId' AS rid FROM graph.nodes x WHERE x.org_id = $1 AND x.coll = 'valueMentions' AND x.doc->>'orgId' = $2 OFFSET 0) v
              WHERE NOT EXISTS (SELECT 1 FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = v.rid) ORDER BY v.id LIMIT $3),
          d AS (DELETE FROM graph.nodes n USING b WHERE n.org_id = $1 AND n.coll = 'valueMentions' AND n.id = b.id RETURNING 1) SELECT count(*) FROM d""",
                                                 org, org_id, max(1, batch_size)), None, write=True) or 0)

    # ---- the orphan sweep --------------------------------------------------------------------------------------
    async def find_orphan_named_entities(self, org_id: str, batch_size: int = 200, marked_before_ms: int | None = None, skip_kinds: list[str] | None = None) -> list[str]:
        """The ids ``delete_orphan_named_entities`` would delete now: no mention, not merged, not of a skipped kind, and with a cutoff marked at or before it."""
        org = current_org_id()
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.find_orphan_named_entities */ SELECT n.id FROM graph.nodes n
            WHERE n.org_id = $1 AND n.coll = 'namedEntities' AND n.doc->>'orgId' = $2 AND n.doc->>'mergedInto' IS NULL
              AND ($3::text[] IS NULL OR NOT (n.doc->>'kind' = ANY($3::text[])))
              AND ($4::bigint IS NULL OR (n.doc->>'orphanedAt' IS NOT NULL AND n.doc->'orphanedAt' <= to_jsonb($4::bigint)))
              AND NOT EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = n.org_id AND e.coll = 'mentionsEntity' AND e.to_coll = 'namedEntities' AND e.to_id = n.id)
            ORDER BY n.id LIMIT $5""", org, org_id, skip_kinds, marked_before_ms, max(1, batch_size)), None)
        return [r["id"] for r in rows]

    async def delete_orphan_named_entities(self, org_id: str, batch_size: int = 200, marked_before_ms: int | None = None, entity_ids: list[str] | None = None) -> list[str]:
        """Delete up to ``batch_size`` orphans (``entity_ids``: only those of them still orphaned, none for an empty list), each checked again under its row lock, so a writer
        that took the mark off first keeps its node. A locked row is left for the next pass."""
        org = current_org_id()
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.delete_orphan_named_entities */ WITH b AS (
            SELECT n.id FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'namedEntities' AND n.doc->>'orgId' = $2 AND n.doc->>'mergedInto' IS NULL
              AND ($3::text[] IS NULL OR n.id = ANY($3::text[]))
              AND ($4::bigint IS NULL OR (n.doc->>'orphanedAt' IS NOT NULL AND n.doc->'orphanedAt' <= to_jsonb($4::bigint)))
              AND NOT EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = n.org_id AND e.coll = 'mentionsEntity' AND e.to_coll = 'namedEntities' AND e.to_id = n.id)
            ORDER BY n.id LIMIT $5 FOR UPDATE OF n SKIP LOCKED),
          del_same_as AS (
            DELETE FROM graph.edges s USING b WHERE s.org_id = $1 AND s.coll = 'sameAs' AND s.from_coll = 'namedEntities' AND s.from_id = b.id)
          DELETE FROM graph.nodes d USING b WHERE d.org_id = $1 AND d.coll = 'namedEntities' AND d.id = b.id RETURNING d.id""",
                                               org, org_id, entity_ids, marked_before_ms, max(1, batch_size)), None, write=True)
        return sorted(r["id"] for r in rows)

    async def move_named_entity_mentions(
        self,
        org_id: str,
        from_key: str,
        to_key: str,
        *,
        set_merged_from: str | None = None,
        only_merged_from: str | None = None,
        dry_run: bool = False,
        transaction: str | None = None,
    ) -> int:
        """Move ``mentionsEntity`` edges of ``org_id``'s records from ``from_key`` to ``to_key``, folding collisions."""
        org = current_org_id()
        _ne_graph_ops.check_named_entity_move(org_id, from_key, to_key, set_merged_from, only_merged_from)
        if dry_run:
            count = await self._q(
                lambda tx: tx.fetchval(
                    """/* pipeshub:graph.move_named_entity_mentions_count */
                    SELECT count(*) FROM graph.edges e
                    JOIN graph.nodes r ON r.org_id = e.org_id AND r.coll = 'records' AND r.id = e.from_id AND r.doc->>'orgId' = $2
                    JOIN graph.nodes f ON f.org_id = e.org_id AND f.coll = 'namedEntities' AND f.id = e.to_id AND f.doc->>'orgId' = $2
                    WHERE e.org_id = $1 AND e.coll = 'mentionsEntity'
                      AND e.from_coll = 'records' AND e.to_coll = 'namedEntities'
                      AND e.to_id = $3 AND e.doc->>'orgId' = $2
                      AND ($4::text IS NULL OR e.doc->>'mergedFrom' = $4::text)""",
                    org, org_id, from_key, only_merged_from,
                ),
                transaction,
            )
            return int(count or 0)

        if org != org_id:
            raise OrgMismatch("cannot move named-entity mentions for another org")

        async def _run(tx: Tx) -> int:
            row = await tx.fetchrow(
                """/* pipeshub:graph.move_named_entity_mentions_target */
                SELECT jsonb_build_object('orgId', n.doc->'orgId', 'mergedInto', n.doc->'mergedInto') AS v
                FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = 'namedEntities' AND n.id = $2
                FOR SHARE""",
                org, to_key,
            )
            target = _doc(row["v"]) if row is not None else None
            _ne_graph_ops.check_named_entity_move_target(
                to_key,
                org_id,
                found=target is not None,
                target_org=(target or {}).get("orgId"),
                target_merged_into=(target or {}).get(_ne_graph_ops.MERGED_INTO_FIELD),
                only_merged_from=only_merged_from,
            )

            total = 0
            while True:
                # Match the reconciler's per-record lock order (advisory lock before row locks) so
                # concurrent record reconciliation and mention moves serialize without deadlock.
                locked_rows = await tx.fetch(
                    """/* pipeshub:graph.move_named_entity_mentions_lock */
                    WITH cand AS (
                        SELECT e.from_id
                        FROM graph.edges e
                        JOIN graph.nodes r ON r.org_id = e.org_id AND r.coll = 'records' AND r.id = e.from_id AND r.doc->>'orgId' = $2
                        WHERE e.org_id = $1 AND e.coll = 'mentionsEntity'
                          AND e.from_coll = 'records' AND e.to_coll = 'namedEntities'
                          AND e.to_id = $3 AND e.doc->>'orgId' = $2
                          AND ($4::text IS NULL OR e.doc->>'mergedFrom' = $4::text)
                        ORDER BY e.from_id COLLATE "C", e.ekey COLLATE "C"
                        LIMIT $5
                    ),
                    locked AS (
                        SELECT DISTINCT c.from_id COLLATE "C" AS fi
                        FROM cand c
                        ORDER BY fi
                    ),
                    held AS (
                        SELECT l.fi, pg_advisory_xact_lock(hashtextextended('mentions:' || $1 || ':' || l.fi, 0))
                        FROM locked l
                        ORDER BY l.fi
                    )
                    SELECT fi FROM held ORDER BY fi""",
                    org, org_id, from_key, only_merged_from, _MOVE_MENTIONS_BATCH,
                )
                locked_rids = [str(r["fi"]) for r in locked_rows or () if r["fi"]]
                if not locked_rids:
                    break
                moved = await tx.fetchval(
                    """/* pipeshub:graph.move_named_entity_mentions */
                    WITH batch AS (
                        SELECT e.org_id, e.coll, e.from_id, e.from_coll, e.to_id, e.to_coll, e.ekey, e.doc
                        FROM graph.edges e
                        JOIN graph.nodes r ON r.org_id = e.org_id AND r.coll = 'records' AND r.id = e.from_id AND r.doc->>'orgId' = $2
                        WHERE e.org_id = $1 AND e.coll = 'mentionsEntity'
                          AND e.from_coll = 'records' AND e.to_coll = 'namedEntities'
                          AND e.to_id = $3 AND e.doc->>'orgId' = $2
                          AND ($5::text IS NULL OR e.doc->>'mergedFrom' = $5::text)
                          AND e.from_id = ANY($8::text[])
                        ORDER BY e.from_id COLLATE "C", e.ekey COLLATE "C"
                        LIMIT $6
                        FOR UPDATE OF e
                    ),
                    target_locks AS (
                        SELECT d.org_id, d.coll, d.from_id, d.from_coll, d.to_id, d.to_coll, d.ekey, d.doc
                        FROM graph.edges d
                        JOIN (SELECT DISTINCT from_coll, from_id FROM batch) bf
                          ON bf.from_coll = d.from_coll AND bf.from_id = d.from_id
                        WHERE d.org_id = $1 AND d.coll = 'mentionsEntity'
                          AND d.to_coll = 'namedEntities' AND d.to_id = $4
                        ORDER BY d.from_coll COLLATE "C", d.from_id COLLATE "C", d.ekey COLLATE "C"
                        FOR UPDATE OF d
                    ),
                    existing_targets AS (
                        SELECT DISTINCT ON (d.from_coll COLLATE "C", d.from_id COLLATE "C")
                               d.org_id, d.coll, d.from_id, d.from_coll, d.to_id, d.to_coll, d.ekey, d.doc
                        FROM target_locks d
                        ORDER BY d.from_coll COLLATE "C", d.from_id COLLATE "C", d.ekey COLLATE "C"
                    ),
                    fold_inputs AS (
                        SELECT DISTINCT ON (b.from_coll COLLATE "C", b.from_id COLLATE "C", t.ekey COLLATE "C")
                               b.org_id, b.coll, b.from_id, b.from_coll, b.ekey AS src_ekey, b.doc AS src_doc,
                               t.ekey AS dst_ekey, t.doc AS dst_doc
                        FROM batch b
                        JOIN existing_targets t ON t.from_coll = b.from_coll AND t.from_id = b.from_id
                        ORDER BY b.from_coll COLLATE "C", b.from_id COLLATE "C", t.ekey COLLATE "C", b.ekey COLLATE "C"
                    ),
                    fold_update AS (
                        UPDATE graph.edges d
                        SET doc = (d.doc || jsonb_build_object(
                            'mentionCount',
                            (CASE WHEN jsonb_typeof(d.doc->'mentionCount') = 'number' THEN (d.doc->>'mentionCount')::bigint ELSE 0 END)
                            + (CASE WHEN jsonb_typeof(f.src_doc->'mentionCount') = 'number' THEN (f.src_doc->>'mentionCount')::bigint ELSE 0 END),
                            'extractors', (
                                SELECT coalesce(jsonb_agg(x.v ORDER BY x.o), '[]'::jsonb) FROM (
                                    SELECT val AS v, min(ord) AS o FROM (
                                        SELECT value AS val, ordinality AS ord
                                        FROM jsonb_array_elements(CASE WHEN jsonb_typeof(d.doc->'extractors') = 'array' THEN d.doc->'extractors' ELSE '[]'::jsonb END) WITH ORDINALITY
                                        UNION ALL
                                        SELECT value AS val, ordinality + 1000000 AS ord
                                        FROM jsonb_array_elements(CASE WHEN jsonb_typeof(f.src_doc->'extractors') = 'array' THEN f.src_doc->'extractors' ELSE '[]'::jsonb END) WITH ORDINALITY
                                    ) u GROUP BY val
                                ) x
                            ),
                            'extractedNames', (
                                SELECT coalesce(jsonb_agg(x.v ORDER BY x.o), '[]'::jsonb) FROM (
                                    SELECT val AS v, min(ord) AS o FROM (
                                        SELECT value AS val, ordinality AS ord
                                        FROM jsonb_array_elements(CASE WHEN jsonb_typeof(d.doc->'extractedNames') = 'array' THEN d.doc->'extractedNames' ELSE '[]'::jsonb END) WITH ORDINALITY
                                        UNION ALL
                                        SELECT value AS val, ordinality + 1000000 AS ord
                                        FROM jsonb_array_elements(CASE WHEN jsonb_typeof(f.src_doc->'extractedNames') = 'array' THEN f.src_doc->'extractedNames' ELSE '[]'::jsonb END) WITH ORDINALITY
                                    ) u GROUP BY val
                                ) x
                            ),
                            'blockIndexes', (
                                SELECT coalesce(jsonb_agg(to_jsonb(x.v) ORDER BY x.v), '[]'::jsonb) FROM (
                                    SELECT DISTINCT (value::text)::bigint AS v FROM (
                                        SELECT value FROM jsonb_array_elements(CASE WHEN jsonb_typeof(d.doc->'blockIndexes') = 'array' THEN d.doc->'blockIndexes' ELSE '[]'::jsonb END)
                                        UNION ALL
                                        SELECT value FROM jsonb_array_elements(CASE WHEN jsonb_typeof(f.src_doc->'blockIndexes') = 'array' THEN f.src_doc->'blockIndexes' ELSE '[]'::jsonb END)
                                    ) u
                                ) x
                            ),
                            'blockIds', (
                                SELECT coalesce(jsonb_agg(x.v ORDER BY x.o), '[]'::jsonb) FROM (
                                    SELECT val AS v, min(ord) AS o FROM (
                                        SELECT value AS val, ordinality AS ord
                                        FROM jsonb_array_elements(CASE WHEN jsonb_typeof(d.doc->'blockIds') = 'array' THEN d.doc->'blockIds' ELSE '[]'::jsonb END) WITH ORDINALITY
                                        UNION ALL
                                        SELECT value AS val, ordinality + 1000000 AS ord
                                        FROM jsonb_array_elements(CASE WHEN jsonb_typeof(f.src_doc->'blockIds') = 'array' THEN f.src_doc->'blockIds' ELSE '[]'::jsonb END) WITH ORDINALITY
                                    ) u GROUP BY val
                                ) x
                            ),
                            'updatedAtTimestamp', GREATEST(
                                CASE WHEN jsonb_typeof(d.doc->'updatedAtTimestamp') = 'number' THEN (d.doc->>'updatedAtTimestamp')::bigint ELSE 0 END,
                                CASE WHEN jsonb_typeof(f.src_doc->'updatedAtTimestamp') = 'number' THEN (f.src_doc->>'updatedAtTimestamp')::bigint ELSE 0 END
                            )
                        )) || CASE
                            WHEN jsonb_typeof(d.doc->'maxEvidence') = 'number' OR jsonb_typeof(f.src_doc->'maxEvidence') = 'number'
                            THEN jsonb_build_object(
                                'maxEvidence',
                                GREATEST(
                                    CASE WHEN jsonb_typeof(d.doc->'maxEvidence') = 'number' THEN (d.doc->>'maxEvidence')::double precision END,
                                    CASE WHEN jsonb_typeof(f.src_doc->'maxEvidence') = 'number' THEN (f.src_doc->>'maxEvidence')::double precision END
                                )
                            )
                            ELSE '{}'::jsonb
                        END
                        FROM fold_inputs f
                        WHERE d.org_id = f.org_id AND d.coll = f.coll AND d.from_id = f.from_id
                          AND d.from_coll = f.from_coll AND d.to_id = $4 AND d.to_coll = 'namedEntities' AND d.ekey = f.dst_ekey
                        RETURNING f.org_id, f.coll, f.from_id, f.from_coll, f.src_ekey, f.dst_doc, f.src_doc
                    ),
                    fold_provenance AS (
                        UPDATE graph.nodes n
                        SET doc = jsonb_set(
                            n.doc,
                            '{mergeProvenanceJson}',
                            to_jsonb((
                                jsonb_set(
                                    coalesce(
                                        CASE
                                            WHEN jsonb_typeof(n.doc->'mergeProvenanceJson') = 'string'
                                             AND (n.doc->>'mergeProvenanceJson') ~ '^[[:space:]]*[{]'
                                            THEN (n.doc->>'mergeProvenanceJson')::jsonb
                                        END,
                                        jsonb_build_object('winnerKey', $4::text)
                                    ),
                                    '{collisions}',
                                    (
                                        SELECT coalesce(jsonb_agg(item ORDER BY item->>'recordId'), '[]'::jsonb)
                                        FROM (
                                            SELECT elem AS item
                                            FROM jsonb_array_elements(
                                                coalesce(
                                                    CASE
                                                        WHEN jsonb_typeof(n.doc->'mergeProvenanceJson') = 'string'
                                                         AND (n.doc->>'mergeProvenanceJson') ~ '^[[:space:]]*[{]'
                                                         AND jsonb_typeof(((n.doc->>'mergeProvenanceJson')::jsonb)->'collisions') = 'array'
                                                        THEN ((n.doc->>'mergeProvenanceJson')::jsonb)->'collisions'
                                                    END,
                                                    '[]'::jsonb
                                                )
                                            ) AS elem
                                            WHERE NOT EXISTS (
                                                SELECT 1 FROM fold_update fu WHERE fu.from_id = elem->>'recordId'
                                            )
                                            UNION ALL
                                            SELECT jsonb_build_object(
                                                'recordId', fu.from_id,
                                                'winner', fu.dst_doc,
                                                'loser', fu.src_doc
                                            ) AS item
                                            FROM fold_update fu
                                        ) combined
                                    ),
                                    true
                                )
                            )::text),
                            true
                        )
                        FROM (SELECT 1 FROM fold_update LIMIT 1) has_folds
                        WHERE n.org_id = $1 AND n.coll = 'namedEntities' AND n.id = $3
                          AND n.doc->>'orgId' = $2 AND $5::text IS NULL
                        RETURNING 1
                    ),
                    fold_delete AS (
                        DELETE FROM graph.edges e USING fold_update f
                        WHERE e.org_id = f.org_id AND e.coll = f.coll AND e.from_id = f.from_id
                          AND e.from_coll = f.from_coll AND e.to_id = $3 AND e.to_coll = 'namedEntities' AND e.ekey = f.src_ekey
                        RETURNING 1
                    ),
                    repoint_rows AS (
                        UPDATE graph.edges e
                        SET to_id = $4,
                            doc = CASE
                                WHEN ($5::text IS NULL AND coalesce(e.doc->>'mergedFrom', $7::text) IS NULL)
                                  OR ($5::text IS NOT NULL AND $7::text IS NULL)
                                THEN e.doc - 'mergedFrom'
                                ELSE e.doc || jsonb_build_object(
                                    'mergedFrom',
                                    CASE WHEN $5::text IS NULL THEN coalesce(e.doc->>'mergedFrom', $7::text) ELSE $7::text END
                                )
                            END
                        FROM batch b
                        WHERE e.org_id = b.org_id AND e.coll = b.coll AND e.from_id = b.from_id
                          AND e.from_coll = b.from_coll AND e.to_id = b.to_id AND e.to_coll = b.to_coll AND e.ekey = b.ekey
                          AND NOT EXISTS (
                              SELECT 1 FROM existing_targets t WHERE t.from_coll = b.from_coll AND t.from_id = b.from_id
                          )
                        RETURNING 1
                    )
                    SELECT (SELECT count(*) FROM fold_delete) + (SELECT count(*) FROM repoint_rows)
                         + 0 * coalesce((SELECT count(*) FROM fold_provenance), 0)""",
                    org, org_id, from_key, to_key, only_merged_from, _MOVE_MENTIONS_BATCH, set_merged_from, locked_rids,
                )
                step = int(moved or 0)
                total += step
                if step == 0 and len(locked_rids) < _MOVE_MENTIONS_BATCH:
                    break

            if only_merged_from is None:
                now = get_epoch_timestamp_in_ms()
                await tx.execute(
                    """/* pipeshub:graph.move_named_entity_same_as */
                    WITH src AS (
                        SELECT s.org_id, s.coll, s.from_id, s.from_coll, s.to_id, s.to_coll, s.ekey
                        FROM graph.edges s
                        WHERE s.org_id = $1 AND s.coll = 'sameAs'
                          AND s.from_coll = 'namedEntities' AND s.from_id = $3
                          AND s.to_coll = 'organizations' AND s.doc->>'orgId' = $2
                        FOR UPDATE OF s
                    ),
                    dedupe AS (
                        DELETE FROM graph.edges e USING src s
                        WHERE e.org_id = s.org_id AND e.coll = s.coll AND e.from_id = s.from_id
                          AND e.from_coll = s.from_coll AND e.to_id = s.to_id AND e.to_coll = s.to_coll AND e.ekey = s.ekey
                          AND EXISTS (
                              SELECT 1 FROM graph.edges d
                              WHERE d.org_id = s.org_id AND d.coll = 'sameAs'
                                AND d.from_coll = 'namedEntities' AND d.from_id = $4
                                AND d.to_coll = 'organizations' AND d.to_id = s.to_id
                          )
                    )
                    UPDATE graph.edges e
                    SET from_id = $4,
                        doc = e.doc || jsonb_build_object('updatedAtTimestamp', to_jsonb($5::bigint))
                    FROM src s
                    WHERE e.org_id = s.org_id AND e.coll = s.coll AND e.from_id = s.from_id
                      AND e.from_coll = s.from_coll AND e.to_id = s.to_id AND e.to_coll = s.to_coll AND e.ekey = s.ekey
                      AND NOT EXISTS (
                          SELECT 1 FROM graph.edges d
                          WHERE d.org_id = s.org_id AND d.coll = 'sameAs'
                            AND d.from_coll = 'namedEntities' AND d.from_id = $4
                            AND d.to_coll = 'organizations' AND d.to_id = s.to_id
                      )""",
                    org, org_id, from_key, to_key, now,
                )
            return total

        return int(await self._q(_run, transaction, write=True))

    async def restore_named_entity_mentions(
        self,
        org_id: str,
        edges: list[dict],
        transaction: str | None = None,
        *,
        expected_edges: list[dict] | None = None,
    ) -> int:
        """Replace stored ``mentionsEntity`` edges with snapshot payloads, dropping absent optional keys."""
        org = current_org_id()
        if not org_id:
            raise ValueError("restoring named-entity mentions requires org_id")
        if org != org_id:
            raise OrgMismatch("cannot restore named-entity mentions for another org")
        if any(isinstance(e, dict) and e.get(_ORG) is not None and e.get(_ORG) != org for e in edges or ()):
            raise OrgMismatch("an edge names an org other than the ambient org")
        prepared = _ne_graph_ops.prepare_restore_mention_edges(org_id, edges, validator=_VALIDATOR)
        raw_expected = (
            _ne_graph_ops.prepare_restore_mention_edges(
                org_id, expected_edges, validator=_VALIDATOR, validate_schema=False, allow_absent=True,
            )
            if expected_edges
            else []
        )
        expected_map = {(rid, eid): want for rid, eid, want in raw_expected}
        if raw_expected:
            for rid, eid, _ in prepared:
                if (rid, eid) not in expected_map:
                    expected_map[(rid, eid)] = None
        expected = [(rid, eid, expected_map[(rid, eid)]) for (rid, eid) in sorted(expected_map)]
        if not prepared:
            return 0

        async def _run(tx: Tx) -> int:
            if expected:
                lock_rids = sorted({rid for rid, _, _ in prepared} | {rid for rid, _, _ in expected})
                exp_fis = [rid for rid, _, _ in expected]
                exp_tis = [eid for _, eid, _ in expected]
                live_rows = await tx.fetch(
                    """/* pipeshub:graph.restore_named_entity_mentions_verify */
                    WITH held AS (
                        SELECT count(pg_advisory_xact_lock(hashtextextended('mentions:' || $1 || ':' || l.fi, 0))) AS n
                        FROM (SELECT DISTINCT u.fi COLLATE "C" AS fi FROM unnest($3::text[]) AS u(fi) ORDER BY fi) l
                    )
                    SELECT e.from_id, e.to_id, e.doc
                    FROM unnest($4::text[], $5::text[]) AS p(fi, ti)
                    JOIN graph.edges e
                      ON e.org_id = $1 AND e.coll = 'mentionsEntity'
                     AND e.from_coll = 'records' AND e.from_id = p.fi
                     AND e.to_coll = 'namedEntities' AND e.to_id = p.ti
                     AND e.doc->>'orgId' = $2
                    WHERE (SELECT n FROM held) >= 0
                    ORDER BY e.from_id COLLATE "C", e.to_id COLLATE "C"
                    FOR UPDATE OF e""",
                    org, org_id, lock_rids, exp_fis, exp_tis,
                )
                live_by_pair = {
                    (str(r["from_id"]), str(r["to_id"])): _doc(r["doc"])
                    for r in live_rows or ()
                }
                _ne_graph_ops.verify_expected_mention_edges(org_id, expected, live_by_pair)

            total = 0
            for idx in range(0, len(prepared), _MOVE_MENTIONS_BATCH):
                chunk = prepared[idx : idx + _MOVE_MENTIONS_BATCH]
                payload = _j([{"fi": rid, "ti": eid, "doc": props} for rid, eid, props in chunk])
                restored = await tx.fetchval(
                    """/* pipeshub:graph.restore_named_entity_mentions */
                    WITH held AS (
                        SELECT count(pg_advisory_xact_lock(hashtextextended('mentions:' || $1 || ':' || l.fi, 0))) AS n
                        FROM (
                            SELECT DISTINCT x.fi COLLATE "C" AS fi
                            FROM jsonb_to_recordset($3::jsonb) AS x(fi text)
                            ORDER BY fi
                        ) l
                    ),
                    r AS (
                        INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                        SELECT $1, 'mentionsEntity', 'records', x.fi, 'namedEntities', x.ti, '', x.doc
                        FROM jsonb_to_recordset($3::jsonb) AS x(fi text, ti text, doc jsonb)
                        JOIN graph.nodes rec
                          ON rec.org_id = $1 AND rec.coll = 'records' AND rec.id = x.fi AND rec.doc->>'orgId' = $2
                        JOIN graph.nodes ent
                          ON ent.org_id = $1 AND ent.coll = 'namedEntities' AND ent.id = x.ti AND ent.doc->>'orgId' = $2
                        WHERE (SELECT n FROM held) >= 0
                        ORDER BY x.fi COLLATE "C", x.ti COLLATE "C"
                        ON CONFLICT (org_id, coll, from_id, from_coll, to_id, to_coll, ekey)
                        DO UPDATE SET doc = EXCLUDED.doc
                        RETURNING 1
                    )
                    SELECT count(*) FROM r""",
                    org, org_id, payload,
                )
                total += int(restored or 0)
            return total

        return int(await self._q(_run, transaction, write=True))

    async def flatten_named_entity_redirects(
        self,
        org_id: str,
        loser_key: str,
        winner_key: str,
        transaction: str | None = None,
    ) -> int:
        """Rewrite ``org_id`` named entities pointing to ``loser_key`` so they redirect straight to ``winner_key``."""
        org = current_org_id()
        if not org_id or not loser_key or not winner_key or loser_key == winner_key:
            return 0
        if org != org_id:
            raise OrgMismatch("cannot flatten named-entity redirects for another org")
        now = get_epoch_timestamp_in_ms()
        _VALIDATOR.validate_node_update(_NE_COLL, {_ne_graph_ops.MERGED_INTO_FIELD: winner_key, "updatedAtTimestamp": now})
        updated = await self._q(
            lambda tx: tx.fetchval(
                """/* pipeshub:graph.flatten_named_entity_redirects */
                WITH updated AS (
                    UPDATE graph.nodes n
                    SET doc = n.doc || jsonb_build_object('mergedInto', $4::text, 'updatedAtTimestamp', to_jsonb($5::bigint))
                    WHERE n.org_id = $1 AND n.coll = 'namedEntities'
                      AND n.doc->>'orgId' = $2 AND n.doc->>'mergedInto' = $3 AND n.id <> $4
                    RETURNING 1
                )
                SELECT count(*) FROM updated""",
                org, org_id, loser_key, winner_key, now,
            ),
            transaction,
            write=True,
        )
        return int(updated or 0)

    async def sync_named_entity_org_links(
        self,
        org_id: str,
        links: list[dict],
        prune_entity_ids: list[str] | None = None,
        transaction: str | None = None,
        *,
        expected_entity_states: dict[str, dict] | None = None,
    ) -> int:
        """Upsert ``sameAs`` edges from live named entities to external organisations of ``org_id`` and prune stale ones."""
        org = current_org_id()
        if not org_id:
            return 0
        if org != org_id:
            raise OrgMismatch("cannot sync named-entity org links for another org")
        now = get_epoch_timestamp_in_ms()
        clean_links, expected_by_id = _ne_graph_ops.prepare_sync_org_links(
            org_id,
            links,
            validator=_VALIDATOR,
            now=now,
            expected_entity_states=expected_entity_states,
        )
        prune_ids = list(dict.fromkeys(str(i) for i in prune_entity_ids or [] if i))
        if not clean_links and not prune_ids:
            return 0

        async def _run(tx: Tx) -> int:
            written = 0
            keep_eids: list[str] = []
            keep_oids: list[str] = []
            lock_ids = sorted({*[link["entityId"] for link in clean_links], *prune_ids, *expected_by_id})
            if lock_ids:
                locked_rows = await tx.fetch(
                    """/* pipeshub:graph.sync_named_entity_org_links_lock */
                    SELECT n.id,
                           n.doc->>'name' AS name,
                           coalesce(n.doc->'aliases', '[]'::jsonb) AS aliases,
                           n.doc->>'mergedInto' AS merged_into
                    FROM graph.nodes n
                    WHERE n.org_id = $1 AND n.coll = 'namedEntities' AND n.id = ANY($3::text[])
                      AND n.doc->>'orgId' = $2
                    ORDER BY n.id COLLATE "C"
                    FOR UPDATE OF n""",
                    org, org_id, lock_ids,
                )
                if expected_by_id:
                    locked_by_id: dict[str, tuple[str, tuple[str, ...], str | None]] = {}
                    for r in locked_rows or ():
                        raw_val = r["aliases"] if "aliases" in r else []
                        if isinstance(raw_val, str):
                            try:
                                raw_aliases = json.loads(raw_val)
                            except ValueError:
                                raw_aliases = []
                        else:
                            raw_aliases = raw_val
                        if not isinstance(raw_aliases, list):
                            raw_aliases = []
                        locked_by_id[str(r["id"])] = (
                            str(r["name"] or ""),
                            tuple(str(a) for a in raw_aliases if a),
                            r["merged_into"],
                        )
                    for eid, expected_state in expected_by_id.items():
                        live = locked_by_id.get(eid)
                        if live is None or live[2] is not None or (live[0], live[1]) != expected_state:
                            raise _ne_graph_ops.NamedEntityStateChangedError(
                                f"named entity {eid!r} changed concurrently before org-link sync",
                            )
            if clean_links:
                eids = [link["entityId"] for link in clean_links]
                oids = [link["organizationId"] for link in clean_links]
                norms = [link["normalizedName"] for link in clean_links]
                srcs = [link["linkSource"] for link in clean_links]
                rows = await tx.fetch(
                    """/* pipeshub:graph.sync_named_entity_org_links */
                    WITH upserted AS (
                        INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                        SELECT $1, 'sameAs', 'namedEntities', ne.id, 'organizations', o.id, '',
                               jsonb_build_object(
                                   'orgId', $2::text,
                                   'normalizedName', l.norm,
                                   'linkSource', l.src,
                                   'createdAtTimestamp', to_jsonb($7::bigint),
                                   'updatedAtTimestamp', to_jsonb($7::bigint)
                               )
                        FROM unnest($3::text[], $4::text[], $5::text[], $6::text[]) AS l(eid, oid, norm, src)
                        JOIN graph.nodes ne
                          ON ne.org_id = $1 AND ne.coll = 'namedEntities' AND ne.id = l.eid
                         AND ne.doc->>'orgId' = $2 AND ne.doc->>'mergedInto' IS NULL
                        JOIN graph.nodes o
                          ON o.org_id = $1 AND o.coll = 'organizations' AND o.id = l.oid
                         AND o.doc->'isExternal' = 'true'::jsonb AND o.doc->>'parentOrgId' = $2
                        ON CONFLICT (org_id, coll, from_id, from_coll, to_id, to_coll, ekey)
                        DO UPDATE SET doc = graph.edges.doc || jsonb_build_object(
                            'normalizedName', EXCLUDED.doc->'normalizedName',
                            'linkSource', EXCLUDED.doc->'linkSource',
                            'updatedAtTimestamp', EXCLUDED.doc->'updatedAtTimestamp'
                        )
                        RETURNING from_id, to_id
                    )
                    SELECT from_id, to_id FROM upserted""",
                    org, org_id, eids, oids, norms, srcs, now,
                )
                written = len(rows)
                keep_eids = [str(r["from_id"]) for r in rows]
                keep_oids = [str(r["to_id"]) for r in rows]
            if prune_ids:
                await tx.execute(
                    """/* pipeshub:graph.prune_named_entity_org_links */
                    DELETE FROM graph.edges e
                    WHERE e.org_id = $1 AND e.coll = 'sameAs'
                      AND e.from_coll = 'namedEntities' AND e.from_id = ANY($3::text[])
                      AND e.to_coll = 'organizations' AND e.doc->>'orgId' = $2
                      AND NOT EXISTS (
                          SELECT 1 FROM unnest($4::text[], $5::text[]) AS k(eid, oid)
                          WHERE k.eid = e.from_id AND k.oid = e.to_id
                      )""",
                    org, org_id, prune_ids, keep_eids, keep_oids,
                )
            return written

        return int(await self._q(_run, transaction, write=True))

    async def mark_orphan_named_entities(self, org_id: str, now_ms: int, batch_size: int = 200) -> int:
        """Mark up to ``batch_size`` unmarked, unmerged nodes that no record mentions as orphaned at ``now_ms``."""
        org = current_org_id()
        _VALIDATOR.validate_node_update(_NE, {"orphanedAt": now_ms})
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.mark_orphan_named_entities */ WITH b AS (
            SELECT n.id FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'namedEntities' AND n.doc->>'orgId' = $2
              AND n.doc->>'orphanedAt' IS NULL AND n.doc->>'mergedInto' IS NULL
              AND NOT EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = n.org_id AND e.coll = 'mentionsEntity' AND e.to_coll = 'namedEntities' AND e.to_id = n.id)
            ORDER BY n.id LIMIT $3 FOR UPDATE OF n SKIP LOCKED),
          u AS (UPDATE graph.nodes t SET doc = t.doc || jsonb_build_object('orphanedAt', $4::bigint) FROM b WHERE t.org_id = $1 AND t.coll = 'namedEntities' AND t.id = b.id RETURNING 1)
          SELECT count(*) FROM u""", org, org_id, max(1, batch_size), now_ms), None, write=True) or 0)

    async def clear_orphan_named_entity_marks(self, org_id: str, batch_size: int = 200) -> int:
        """Take the mark off up to ``batch_size`` marked nodes that a record mentions again."""
        org = current_org_id()
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.clear_orphan_named_entity_marks */ WITH b AS (
            SELECT n.id FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'namedEntities' AND n.doc->>'orgId' = $2 AND n.doc->>'orphanedAt' IS NOT NULL
              AND EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = n.org_id AND e.coll = 'mentionsEntity' AND e.to_coll = 'namedEntities' AND e.to_id = n.id)
            ORDER BY n.id LIMIT $3 FOR UPDATE OF n SKIP LOCKED),
          u AS (UPDATE graph.nodes t SET doc = t.doc - 'orphanedAt' FROM b WHERE t.org_id = $1 AND t.coll = 'namedEntities' AND t.id = b.id RETURNING 1)
          SELECT count(*) FROM u""", org, org_id, max(1, batch_size)), None, write=True) or 0)

    async def delete_dangling_named_entity_mentions(self, entity_ids: list[str]) -> int:
        """Remove the mention edges that point at one of ``entity_ids`` that no longer exists (a writer's edge that committed while the sweep deleted
        the node; a node created anew keeps its edges). Neo4j removes a node's edges with it and answers 0; here the edge is not tied to its node."""
        org = current_org_id()
        if not entity_ids:
            return 0
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.delete_dangling_named_entity_mentions */ WITH d AS (
            DELETE FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'mentionsEntity' AND e.to_coll = 'namedEntities' AND e.to_id = ANY($2::text[])
              AND NOT EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = e.org_id AND n.coll = 'namedEntities' AND n.id = e.to_id) RETURNING 1)
          SELECT count(*) FROM d""", org, list(dict.fromkeys(entity_ids))), None, write=True) or 0)

    # ---- persist retries and re-extraction jobs ----------------------------------------------------------------
    async def schedule_named_entity_persist_retry(self, org_id: str, record_id: str, error: str, attempts_so_far: int = 0) -> int:
        """Record a failed write of ``record_id``: due again after a backoff that doubles with each failure (from the larger of the stored count and
        ``attempts_so_far``), capped. Returns the failure count."""
        org = current_org_id()
        now = get_epoch_timestamp_in_ms()
        marker = _marker(org, org_id, record_id, attempts=attempts_so_far + 1, lastError=error[:200])
        _VALIDATOR.validate_node(_RETRIES, marker)
        due = now + int(min(PERSIST_RETRY_MAX_MS, PERSIST_RETRY_BASE_MS * 2.0 ** min(attempts_so_far, 64)))
        # one statement, so two first failures of a record count both: the second waits for the first's row and adds to it
        attempts = await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.schedule_named_entity_persist_retry */ INSERT INTO graph.nodes AS t (org_id, coll, id, doc)
            VALUES ($1, 'namedEntityPersistRetries', $2, $3::jsonb) ON CONFLICT (org_id, coll, id) DO UPDATE SET doc = t.doc || jsonb_build_object(
              'attempts', greatest(CASE WHEN jsonb_typeof(t.doc->'attempts') = 'number' THEN (t.doc->>'attempts')::numeric ELSE 0 END, $4::numeric) + 1,
              'dueAt', $5::bigint + least($6::numeric, floor($7::numeric * power(2::numeric, least(greatest(
                CASE WHEN jsonb_typeof(t.doc->'attempts') = 'number' THEN (t.doc->>'attempts')::numeric ELSE 0 END, $4::numeric), 64)))),
              'lastError', $8::text, 'updatedAtTimestamp', $5::bigint)
            RETURNING (t.doc->>'attempts')::int""", org, record_id, _j({**marker, "id": record_id, "dueAt": due}), attempts_so_far, now,
                                                         PERSIST_RETRY_MAX_MS, PERSIST_RETRY_BASE_MS, error[:200]), None, write=True)
        return int(attempts)

    async def schedule_named_entity_reextract(self, org_id: str, record_id: str) -> None:
        """Queue ``record_id`` to be extracted again from its stored blocks, due now. A pending re-extraction keeps its failure count and an earlier
        due time; a pending write retry becomes the job with its count reset."""
        org = current_org_id()
        marker = _marker(org, org_id, record_id, reextract=True)
        _VALIDATOR.validate_node(_RETRIES, marker)
        await self._q(lambda tx: tx.execute("""/* pipeshub:graph.schedule_named_entity_reextract */ INSERT INTO graph.nodes AS t (org_id, coll, id, doc)
            VALUES ($1, 'namedEntityPersistRetries', $2, $3::jsonb) ON CONFLICT (org_id, coll, id) DO UPDATE SET doc = t.doc || jsonb_build_object(
              'reextract', true, 'updatedAtTimestamp', $4::bigint,
              'attempts', CASE WHEN t.doc->'reextract' = 'true'::jsonb THEN coalesce(t.doc->'attempts', '0'::jsonb) ELSE '0'::jsonb END,
              'dueAt', CASE WHEN t.doc->>'dueAt' IS NOT NULL AND t.doc->'dueAt' < to_jsonb($4::bigint) THEN t.doc->'dueAt' ELSE to_jsonb($4::bigint) END)""",
                                             org, record_id, _j({**marker, "id": record_id}), marker["updatedAtTimestamp"]), None, write=True)

    async def schedule_named_entity_reproject(self, org_id: str, record_id: str) -> None:
        """Queue ``record_id``'s stored extraction to be written again, due now, counting no failure; a record with a pending marker keeps it."""
        org = current_org_id()
        marker = _marker(org, org_id, record_id, lastError="reproject")
        _VALIDATOR.validate_node(_RETRIES, marker)
        await self._q(lambda tx: tx.execute("""/* pipeshub:graph.schedule_named_entity_reproject */ INSERT INTO graph.nodes (org_id, coll, id, doc)
            VALUES ($1, 'namedEntityPersistRetries', $2, $3::jsonb) ON CONFLICT (org_id, coll, id) DO NOTHING""", org, record_id, _j({**marker, "id": record_id})), None, write=True)

    async def get_due_named_entity_persist_retries(self, limit: int, *, reextract: bool = False) -> list[dict]:
        """The retries due now (or the re-extraction jobs), oldest first, of the ambient org, or of every org under a system context."""
        now = get_epoch_timestamp_in_ms()
        rows: list[dict] = []
        errors: list[tuple[str, Exception]] = []
        for org_id in await self._sweep_orgs():
            with self._sweep(org_id, errors):
                org = current_org_id()
                rows += [_doc(r["doc"]) for r in await self._q(lambda tx, org=org: tx.fetch("""/* pipeshub:graph.get_due_named_entity_persist_retries */ SELECT doc FROM graph.nodes
                    WHERE org_id = $1 AND coll = 'namedEntityPersistRetries' AND doc->>'dueAt' IS NOT NULL AND doc->'dueAt' <= to_jsonb($2::bigint)
                      AND coalesce(doc->'reextract' = 'true'::jsonb, false) = $3 ORDER BY doc->'dueAt', id LIMIT $4""", org, now, reextract, max(1, limit)), None)]
        self._raise_failed(errors)
        rows.sort(key=lambda d: (d["dueAt"], d["id"]))
        return [{"recordId": d["id"], "orgId": d.get(_ORG), "attempts": d.get("attempts"), "dueAt": d["dueAt"]} for d in rows[:max(1, limit)]]

    async def clear_named_entity_persist_retry(self, record_id: str, due_at: int | None, transaction: str | None = None) -> bool:
        """Drop the record's retry, only while its due time is still ``due_at`` (whatever is pending when none). Whether one was dropped. Without a
        transaction, a system context drops it from whichever org holds it."""
        dropped = False
        errors: list[tuple[str, Exception]] = []
        for org_id in [None] if transaction else await self._sweep_orgs():
            with self._sweep(org_id, errors):
                org = current_org_id()
                dropped |= bool(await self._q(lambda tx, org=org: tx.fetch("""/* pipeshub:graph.clear_named_entity_persist_retry */
                    WITH held AS (
                        SELECT pg_advisory_xact_lock(hashtextextended('mentions:' || $1 || ':' || $2, 0))
                        WHERE $4::boolean
                    )
                    DELETE FROM graph.nodes WHERE org_id = $1
                    AND coll = 'namedEntityPersistRetries' AND id = $2 AND ($3::bigint IS NULL OR doc->'dueAt' = to_jsonb($3::bigint))
                    AND (SELECT count(*) FROM held) >= 0 RETURNING 1""",
                                                                  org, record_id, due_at, bool(transaction)), transaction, write=True))
        self._raise_failed(errors)
        return dropped


async def _replace_values(tx: Tx, org: str, record_id: str, docs: list[dict]) -> None:
    rows = {d["id"]: {k: v for k, v in d.items() if v is not None} for d in docs}      # a repeated id: the last one wins; a null is not stored (``SET v = doc``)
    held = None
    if 0 < len(record_id) <= 200:
        # One statement finds the rows by the vetted read of graph_0007 and deletes them, so a row committed in between cannot be missed, as with the
        # plain delete. It deletes nothing when the read is at its bound (it may be partial): the plain delete then runs.
        held = await tx.fetchval("""/* pipeshub:graph.replace_named_entity_values_stale_vetted */ WITH h AS MATERIALIZED (
                SELECT node_id FROM graph.value_mentions_by_records($2::text[])),
              d AS (DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'valueMentions' AND id IN (SELECT node_id FROM h) AND doc->>'recordId' = $5
                AND id <> ALL($3::text[]) AND (SELECT count(*) FROM h) < $4 RETURNING 1)
            SELECT count(*) FROM h""", org, [record_id], list(rows), MENTIONS_BOUND, record_id)
    if held is None or held >= MENTIONS_BOUND:
        await tx.execute("""/* pipeshub:graph.replace_named_entity_values_stale */ DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'valueMentions'
            AND doc->>'recordId' = $2 AND id <> ALL($3::text[])""", org, record_id, list(rows))
    if rows:
        await tx.execute("""/* pipeshub:graph.replace_named_entity_values */ INSERT INTO graph.nodes AS t (org_id, coll, id, doc)
            SELECT $1, 'valueMentions', x.id, x.doc FROM jsonb_to_recordset($2::jsonb) AS x(id text, doc jsonb) ORDER BY x.id
            ON CONFLICT (org_id, coll, id) DO UPDATE SET doc = EXCLUDED.doc""", org, _j([{"id": i, "doc": rows[i]} for i in sorted(rows)]))
