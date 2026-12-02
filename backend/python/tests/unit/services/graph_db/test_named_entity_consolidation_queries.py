"""Query and contract tests for named-entity consolidation and org-linking across Arango, Neo4j and Postgres."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import (
    EDGE_COLLECTION_TO_RELATIONSHIP,
    Neo4jRelationshipType,
)
from app.core.org_context import MissingOrgContext, OrgContext, OrgMismatch, bind
from app.modules.named_entities.graph_ops import (
    _EDGE_MOVE_BATCH,
    ALIAS_AQL,
    DANGLING_SAME_AS_AQL,
    DEDUPE_MOVE_SAME_AS_AQL,
    DEDUPE_SAME_AS_AQL,
    FIND_UNPAIRED_ALIASES_AQL,
    FLATTEN_REDIRECTS_AQL,
    FLATTEN_REDIRECTS_CYPHER,
    LINKED_NAMED_ENTITIES_AQL,
    LINKED_NAMED_ENTITIES_CYPHER,
    LINKED_ORGS_AQL,
    LINKED_ORGS_CYPHER,
    MEMBERSHIP_AQL,
    MEMBERSHIP_CYPHER,
    MENTIONS_FROM_RECORDS_AQL,
    MENTIONS_FROM_RECORDS_CYPHER,
    MENTIONS_IN_RECORDS_AQL,
    MENTIONS_IN_RECORDS_CYPHER,
    MOVE_MENTIONS_COUNT_AQL,
    MOVE_MENTIONS_COUNT_CYPHER,
    MOVE_MENTIONS_CYPHER,
    MOVE_MENTIONS_FIND_AQL,
    MOVE_MENTIONS_FIND_CYPHER,
    MOVE_MENTIONS_FOLD_AQL,
    MOVE_MENTIONS_FOLD_COUNTS_AQL,
    MOVE_MENTIONS_FOLD_REMOVE_AQL,
    MOVE_MENTIONS_REPOINT_AQL,
    MOVE_MENTIONS_TARGET_AQL,
    MOVE_SAME_AS_CYPHER,
    PAGE_CONSOLIDATION_AQL,
    PAGE_CONSOLIDATION_CYPHER,
    PRUNE_SAME_AS_AQL,
    PRUNE_SAME_AS_CYPHER,
    RECORD_COMENTIONS_AQL,
    RECORD_COMENTIONS_CYPHER,
    REMOVE_ALIAS_AQL,
    REMOVE_ALIAS_CYPHER,
    REPAIR_ALIAS_PAIRS_AQL,
    REPOINT_MOVE_SAME_AS_AQL,
    RESTORE_MENTIONS_AQL,
    RESTORE_MENTIONS_CYPHER,
    SCAN_DANGLING_SAME_AS_AQL,
    SHARED_RECORDS_AQL,
    SYNC_SAME_AS_AQL,
    SYNC_SAME_AS_CYPHER,
    NamedEntityStateChangedError,
    assemble_pair_evidence,
    ensure_named_entity_indexes,
    ensure_unique_same_as,
    mention_edges_match,
    named_entity_neo4j_indexes,
)
from app.schema.arango.edges import same_as_schema
from app.schema.arango.graph import EDGE_DEFINITIONS
from app.schema.node_schema_registry import EDGE_SCHEMA_REGISTRY
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.arango.arango_http_provider import (
    EDGE_COLLECTIONS as ARANGO_EDGE_COLLECTIONS,
)
from app.services.graph_db.arango.arango_http_provider import (
    ArangoHTTPProvider,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

ORG = "org-1"
SAME_AS = CollectionNames.SAME_AS.value
NAMED_ENTITIES = CollectionNames.NAMED_ENTITIES.value
ORGS = CollectionNames.ORGS.value


def _neo4j(rows: list[dict[str, Any]] | None = None) -> Neo4jProvider:
    p = Neo4jProvider(logger=logging.getLogger("test"), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.opens_explicit_transaction = MagicMock(return_value=True)
    p.client.begin_transaction = AsyncMock(return_value="neo-txn")
    p.client.commit_transaction = AsyncMock()
    p.client.rollback_transaction = AsyncMock()
    p.client.execute_query = AsyncMock(return_value=rows or [])
    p.execute_query = AsyncMock(return_value=rows or [])
    return p


def _arango(rows: list[Any] | None = None) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=logging.getLogger("test"), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.http_client.execute_aql = AsyncMock(return_value=rows or [])
    p.execute_query = AsyncMock(return_value=rows or [])
    return p


class _PgTx:
    def __init__(self, handler: Callable[[str, str, tuple[object, ...]], Awaitable[Any]]) -> None:
        self.calls: list[tuple[str, str, tuple[object, ...]]] = []
        self._handler = handler

    async def fetch(self, sql: str, *args: object) -> list[dict[str, Any]]:
        self.calls.append(("fetch", sql, args))
        return await self._handler("fetch", sql, args)

    async def fetchrow(self, sql: str, *args: object) -> dict[str, Any] | None:
        self.calls.append(("fetchrow", sql, args))
        return await self._handler("fetchrow", sql, args)

    async def fetchval(self, sql: str, *args: object) -> Any:  # noqa: ANN401
        self.calls.append(("fetchval", sql, args))
        return await self._handler("fetchval", sql, args)

    async def execute(self, sql: str, *args: object) -> str:
        self.calls.append(("execute", sql, args))
        return await self._handler("execute", sql, args)


def _pg(
    handler: Callable[[str, str, tuple[object, ...]], Awaitable[Any]] | None = None,
) -> tuple[PostgresGraphProvider, _PgTx]:
    async def default_handler(kind: str, sql: str, args: tuple[object, ...]) -> Any:  # noqa: ANN401
        if kind == "fetchval":
            return 0
        if kind == "fetchrow":
            return None
        if kind == "fetch":
            return []
        return "OK"

    tx = _PgTx(handler or default_handler)
    p = PostgresGraphProvider(logging.getLogger("pg-test"), MagicMock())

    async def _q(
        fn: Callable[[_PgTx], Awaitable[Any]],
        transaction: str | None = None,
        *,
        write: bool = False,
        isolation: str = "read_committed",
    ) -> Any:  # noqa: ANN401
        p._seen_isolations.append((transaction, isolation))  # type: ignore[attr-defined]
        return await fn(tx)

    p._seen_isolations = []  # type: ignore[attr-defined]
    p._q = _q
    return p, tx


@contextmanager
def _in_org(org_id: str = ORG) -> Iterator[None]:
    with bind(OrgContext(org_id, "user-1", "job", "job:test", "t")):
        yield


class TestSameAsSchemaAndIndexes:
    def test_same_as_constants_and_schema_wiring(self) -> None:
        assert SAME_AS == "sameAs"
        assert Neo4jRelationshipType.SAME_AS.value == "SAME_AS"
        assert EDGE_COLLECTION_TO_RELATIONSHIP[SAME_AS] == "SAME_AS"
        assert SAME_AS in EDGE_SCHEMA_REGISTRY
        assert same_as_schema["rule"]["required"] == ["orgId", "createdAtTimestamp"]
        assert same_as_schema["level"] == "strict"

        edge_def = next(d for d in EDGE_DEFINITIONS if d["edge_collection"] == SAME_AS)
        assert edge_def["from_vertex_collections"] == [NAMED_ENTITIES]
        assert edge_def["to_vertex_collections"] == [ORGS]

        edge_colls = dict(ARANGO_EDGE_COLLECTIONS)
        assert SAME_AS in edge_colls

    def test_neo4j_index_includes_same_as_org(self) -> None:
        stmts = named_entity_neo4j_indexes()
        assert any("same_as_org" in s and "SAME_AS" in s and "r.orgId" in s for s in stmts)

    async def test_ensure_unique_same_as_dedupes_then_retries(self) -> None:
        http_client = MagicMock(
            ensure_persistent_index=AsyncMock(side_effect=[False, True]),
            execute_aql=AsyncMock(return_value=[]),
        )
        assert await ensure_unique_same_as(http_client) is True
        assert http_client.ensure_persistent_index.await_count == 2
        http_client.execute_aql.assert_awaited_once_with(DEDUPE_SAME_AS_AQL)

    async def test_ensure_named_entity_indexes_includes_same_as(self) -> None:
        http_client = MagicMock(
            ensure_persistent_index=AsyncMock(return_value=True),
            execute_aql=AsyncMock(return_value=[]),
        )
        await ensure_named_entity_indexes(http_client)
        calls = [(c.args[0], c.args[1]) for c in http_client.ensure_persistent_index.await_args_list]
        assert (SAME_AS, ["orgId", "_to"]) in calls
        assert (SAME_AS, ["_from", "_to"]) in calls


class TestPageNamedEntitiesForConsolidation:
    async def test_arango_and_neo4j_pagination(self) -> None:
        row = {
            "id": "e1",
            "kind": "organization",
            "name": "Acme",
            "normKey": "acme",
            "aliases": ["Acme", "Acme Corp"],
            "normalizedAliases": ["acme", "acme corp"],
            "createdAtTimestamp": 123,
        }
        arango = _arango([row])
        got_a = await arango.page_named_entities_for_consolidation(ORG, ["organization"], 50, after_key="e0")
        assert got_a == [row]
        stmt_a, binds_a, *_ = arango.execute_query.await_args.args
        assert stmt_a == PAGE_CONSOLIDATION_AQL
        assert binds_a == {"orgId": ORG, "kinds": ["organization"], "afterKey": "e0", "limit": 50}
        assert "mergedInto == null" in stmt_a and "SORT n._key" in stmt_a

        neo = _neo4j([row])
        got_n = await neo.page_named_entities_for_consolidation(ORG, [], 50)
        assert got_n == [row]
        stmt_n, binds_n, *_ = neo.execute_query.await_args.args
        assert stmt_n == PAGE_CONSOLIDATION_CYPHER
        assert binds_n == {"orgId": ORG, "kinds": [], "afterKey": "", "limit": 50}
        assert "mergedInto IS NULL" in stmt_n and "ORDER BY n.id" in stmt_n

        assert await arango.page_named_entities_for_consolidation("", ["organization"], 10) == []

    async def test_postgres_pagination_and_org_context(self) -> None:
        pg, _ = _pg()
        with pytest.raises(MissingOrgContext):
            await pg.page_named_entities_for_consolidation("", ["organization"], 10)

        async def handler(kind: str, sql: str, args: tuple[object, ...]) -> list[dict[str, Any]]:
            return [{
                "id": "e1",
                "v": {
                    "kind": "organization",
                    "name": "Acme",
                    "normKey": "acme",
                    "aliases": ["Acme"],
                    "normalizedAliases": ["acme"],
                    "createdAtTimestamp": 42,
                },
            }]

        pg, tx = _pg(handler)
        with _in_org():
            got = await pg.page_named_entities_for_consolidation(ORG, ["organization"], 25, after_key="a")
        assert got == [{
            "id": "e1",
            "kind": "organization",
            "name": "Acme",
            "normKey": "acme",
            "aliases": ["Acme"],
            "normalizedAliases": ["acme"],
            "createdAtTimestamp": 42,
        }]
        sql = tx.calls[0][1]
        assert "pipeshub:graph.page_named_entities_for_consolidation" in sql
        assert 'COLLATE "C"' in sql
        assert "mergedInto' IS NULL" in sql
        assert tx.calls[0][2] == (ORG, ORG, ["organization"], "a", 25)


class TestPairEvidence:
    def test_assemble_pair_evidence_ranks_comentions_and_drops_empty_pairs(self) -> None:
        shared = [
            {"leftId": "a", "rightId": "b", "recordId": "r1", "recordName": "Contract", "leftNames": ["Acme"], "rightNames": ["Acme Traders"]},
            {"leftId": "a", "rightId": "b", "recordId": "r2", "recordName": "Note", "leftNames": ["Acme"], "rightNames": ["Acme Traders"]},
        ]
        samples = [
            {"entityId": "a", "recordId": "r1", "recordName": "Contract", "names": ["Acme"]},
            {"entityId": "a", "recordId": "r3", "recordName": "Memo", "names": ["Acme"]},
            {"entityId": "b", "recordId": "r1", "recordName": "Contract", "names": ["Acme Traders"]},
            {"entityId": "b", "recordId": "r4", "recordName": "Email", "names": ["Acme Traders"]},
        ]
        comentions = [
            {"recordId": "r1", "id": "p1", "kind": "person", "name": "Jane Doe"},
            {"recordId": "r3", "id": "p1", "kind": "person", "name": "Jane Doe"},
            {"recordId": "r4", "id": "p1", "kind": "person", "name": "Jane Doe"},
            {"recordId": "r1", "id": "p2", "kind": "organization", "name": "Beta LLC"},
            {"recordId": "r1", "id": "a", "kind": "organization", "name": "Acme"},
        ]
        out = assemble_pair_evidence(
            [("a", "b"), ("c", "d")],
            shared,
            samples,
            comentions,
            max_shared_records=1,
            max_shared_comentions=2,
        )
        assert len(out) == 1
        pair = out[0]
        assert pair["leftId"] == "a" and pair["rightId"] == "b"
        assert len(pair["sharedRecords"]) == 1
        assert pair["sharedRecords"][0]["recordId"] == "r1"
        assert [c["id"] for c in pair["sharedCoMentions"]] == ["p1", "p2"]

        # Shared rows where either endpoint lacks live entity validation are excluded.
        merged_or_missing = assemble_pair_evidence(
            [("a", "b"), ("a", "ghost")],
            [
                *shared,
                {"leftId": "a", "rightId": "ghost", "recordId": "r5", "recordName": "Leaky", "leftNames": ["Acme"], "rightNames": ["Ghost"]},
            ],
            samples,
            comentions,
            max_shared_records=5,
            max_shared_comentions=5,
            valid_entity_ids={"a", "b"},
        )
        assert [(row["leftId"], row["rightId"]) for row in merged_or_missing] == [("a", "b")]
        # When valid_entity_ids is omitted, endpoints absent from sample_rows fail endpoint validation too.
        inferred = assemble_pair_evidence(
            [("a", "b"), ("a", "ghost")],
            [
                *shared,
                {"leftId": "a", "rightId": "ghost", "recordId": "r5", "recordName": "Leaky", "leftNames": ["Acme"], "rightNames": ["Ghost"]},
            ],
            samples,
            comentions,
            max_shared_records=5,
            max_shared_comentions=5,
        )
        assert [(row["leftId"], row["rightId"]) for row in inferred] == [("a", "b")]
        assert "leftNode" in SHARED_RECORDS_AQL and "rightNode" in SHARED_RECORDS_AQL
        assert "leftNode.orgId == @orgId" in SHARED_RECORDS_AQL and "rightNode.mergedInto == null" in SHARED_RECORDS_AQL

    async def test_pair_evidence_executes_bridge_cap_and_live_record_filters(self) -> None:
        async def answer(statement: str, binds: dict[str, Any], transaction: str | None = None) -> list[dict[str, Any]]:
            if "SHARED_RECORDS" in statement or "e2" in statement:
                return [{"leftId": "a", "rightId": "b", "recordId": "r1", "recordName": "Doc", "leftNames": ["Acme"], "rightNames": ["Acme Corp"]}]
            if "entityId" in statement or "names" in statement:
                return [
                    {"entityId": "a", "recordId": "r1", "recordName": "Doc", "names": ["Acme"]},
                    {"entityId": "b", "recordId": "r1", "recordName": "Doc", "names": ["Acme Corp"]},
                ]
            return [{"recordId": "r1", "id": "p1", "kind": "person", "name": "Ada"}]

        for make in (_arango, _neo4j):
            p = make()
            p.execute_query = AsyncMock(side_effect=answer)
            out = await p.get_named_entity_pair_evidence(ORG, [("a", "b"), ("a", "a")], max_bridge_degree=250)
            assert len(out) == 1
            comention_call = p.execute_query.await_args_list[-1]
            assert comention_call.args[1]["maxBridgeDegree"] == 250
            assert comention_call.args[1]["bridgeLimit"] == 251
            assert await p.get_named_entity_pair_evidence(ORG, []) == []
            assert p.execute_query.await_count == 3

    async def test_postgres_pair_evidence_checks_org_context_and_queries(self) -> None:
        pg, _ = _pg()
        with pytest.raises(MissingOrgContext):
            await pg.get_named_entity_pair_evidence(ORG, [])

        async def handler(kind: str, sql: str, args: tuple[object, ...]) -> list[dict[str, Any]]:
            if "pair_evidence_shared" in sql:
                return [{"left_id": "a", "right_id": "b", "record_id": "r1", "v": {"recordName": "R1", "leftNames": ["Acme"], "rightNames": ["Acme Traders"]}}]
            if "pair_evidence_sample" in sql:
                return [
                    {"entity_id": "a", "record_id": "r1", "v": {"recordName": "R1", "names": ["Acme"]}},
                    {"entity_id": "b", "record_id": "r1", "v": {"recordName": "R1", "names": ["Acme Traders"]}},
                ]
            return [{"record_id": "r1", "id": "p1", "v": {"kind": "person", "name": "Ada"}}]

        pg, tx = _pg(handler)
        with _in_org():
            out = await pg.get_named_entity_pair_evidence(ORG, [("a", "b")], max_bridge_degree=300)
        assert len(out) == 1
        assert [c["id"] for c in out[0]["sharedCoMentions"]] == ["p1"]
        assert "deg.to_id = c.id" in tx.calls[-1][1]
        assert tx.calls[-1][2][3:] == (301, 300)


class TestMoveNamedEntityMentions:
    @pytest.mark.parametrize("make", [_arango, _neo4j], ids=["arango", "neo4j"])
    async def test_move_validation_guards(self, make: Callable[[], IGraphDBProvider]) -> None:
        p = make()
        for kwargs in (
            {"org_id": "", "from_key": "a", "to_key": "b", "set_merged_from": "a"},
            {"org_id": ORG, "from_key": "", "to_key": "b", "set_merged_from": "a"},
            {"org_id": ORG, "from_key": "a", "to_key": "a", "set_merged_from": "a"},
            {"org_id": ORG, "from_key": "a", "to_key": "b"},
        ):
            with pytest.raises(ValueError):
                await p.move_named_entity_mentions(**kwargs)

    async def test_dry_run_counts_without_writing_on_all_backends(self) -> None:
        arango = _arango([4])
        assert await arango.move_named_entity_mentions(ORG, "a", "b", set_merged_from="a", dry_run=True) == 4
        assert arango.execute_query.await_args.args[0] == MOVE_MENTIONS_COUNT_AQL

        neo = _neo4j([{"moved": 3}])
        assert await neo.move_named_entity_mentions(ORG, "a", "b", set_merged_from="a", dry_run=True) == 3
        assert neo.execute_query.await_args.args[0] == MOVE_MENTIONS_COUNT_CYPHER

        pg, tx = _pg(AsyncMock(return_value=5))
        with _in_org():
            assert await pg.move_named_entity_mentions(ORG, "a", "b", set_merged_from="a", dry_run=True) == 5
        assert "pipeshub:graph.move_named_entity_mentions_count" in tx.calls[0][1]

    async def test_arango_move_folds_repoints_and_transfers_same_as(self) -> None:
        left = ["k1", "k2"]
        seen_repoint_keys: list[list[str]] = []
        seen_fold_binds: list[dict[str, Any]] = []
        seen_txns: list[tuple[str, str | None]] = []

        async def answer(stmt: str, binds: dict[str, Any], transaction: str | None = None) -> list[Any]:
            seen_txns.append((stmt, transaction))
            if "LET t = DOCUMENT(@toId)" in stmt:
                return [{"orgId": ORG, "mergedInto": None}]
            if stmt == MOVE_MENTIONS_FIND_AQL:
                return list(left[: binds["batch"]])
            if stmt == MOVE_MENTIONS_FOLD_COUNTS_AQL:
                return [{"key": "k1", "mentionCount": 3}] if "k1" in binds["keys"] else []
            if stmt == MOVE_MENTIONS_FOLD_AQL:
                seen_fold_binds.append(dict(binds))
                return ["k1"] if "k1" in binds["keys"] else []
            if stmt == MOVE_MENTIONS_FOLD_REMOVE_AQL:
                for k in binds["foldedKeys"]:
                    left.remove(k)
                return [1]
            if stmt == MOVE_MENTIONS_REPOINT_AQL:
                seen_repoint_keys.append(list(binds["keys"]))
                for k in binds["keys"]:
                    left.remove(k)
                return [1]
            return []

        p = _arango()
        p.begin_transaction = AsyncMock(return_value="txn-1")
        p.commit_transaction = AsyncMock()
        p.rollback_transaction = AsyncMock()
        p.execute_query = AsyncMock(side_effect=answer)
        moved = await p.move_named_entity_mentions(ORG, "loser", "winner", set_merged_from="loser")
        assert moved == 2
        assert seen_repoint_keys == [["k2"]]
        assert seen_fold_binds == [{
            "orgId": ORG,
            "fromId": f"{CollectionNames.NAMED_ENTITIES.value}/loser",
            "toId": f"{CollectionNames.NAMED_ENTITIES.value}/winner",
            "onlyMergedFrom": None,
            "keys": ["k1"],
            "mentionCounts": {"k1": 3},
        }]
        stmts = [c.args[0] for c in p.execute_query.await_args_list]
        assert stmts == [
            MOVE_MENTIONS_TARGET_AQL,
            MOVE_MENTIONS_FIND_AQL,
            MOVE_MENTIONS_FOLD_COUNTS_AQL,
            MOVE_MENTIONS_FOLD_AQL,
            MOVE_MENTIONS_FOLD_REMOVE_AQL,
            MOVE_MENTIONS_REPOINT_AQL,
            MOVE_MENTIONS_FIND_AQL,
            DEDUPE_MOVE_SAME_AS_AQL,
            REPOINT_MOVE_SAME_AS_AQL,
        ]
        assert (MOVE_MENTIONS_FIND_AQL, "txn-1") in seen_txns
        assert (MOVE_MENTIONS_FOLD_COUNTS_AQL, "txn-1") in seen_txns
        assert (MOVE_MENTIONS_FOLD_AQL, "txn-1") in seen_txns
        assert (MOVE_MENTIONS_FOLD_REMOVE_AQL, "txn-1") in seen_txns
        assert (MOVE_MENTIONS_REPOINT_AQL, "txn-1") in seen_txns
        assert "onlyMergedFrom" in MOVE_MENTIONS_FOLD_AQL and "onlyMergedFrom" in MOVE_MENTIONS_REPOINT_AQL
        assert "HAS(@mentionCounts, e._key)" in MOVE_MENTIONS_FOLD_AQL
        assert f"REMOVE e IN {CollectionNames.MENTIONS_ENTITY.value}" not in MOVE_MENTIONS_FOLD_AQL
        assert "existing.maxEvidence != null OR e.maxEvidence != null" in MOVE_MENTIONS_FOLD_AQL
        assert p.commit_transaction.await_count >= 2
        p.rollback_transaction.assert_not_awaited()

        # Target check runs first; retryable batch selection runs inside transaction.
        assert seen_txns[0] == (MOVE_MENTIONS_TARGET_AQL, None)
        assert seen_txns[1] == (MOVE_MENTIONS_FIND_AQL, "txn-1")

        # Partial failure between fold update and fold remove aborts the stream transaction cleanly.
        failing = _arango()
        failing.begin_transaction = AsyncMock(return_value="txn-fail")
        failing.commit_transaction = AsyncMock()
        failing.rollback_transaction = AsyncMock()
        fail_txns: list[tuple[str, str | None]] = []

        async def fail_remove(stmt: str, binds: dict[str, Any], transaction: str | None = None) -> list[Any]:
            fail_txns.append((stmt, transaction))
            if "LET t = DOCUMENT(@toId)" in stmt:
                return [{"orgId": ORG, "mergedInto": None}]
            if stmt == MOVE_MENTIONS_FIND_AQL:
                return ["k1"]
            if stmt == MOVE_MENTIONS_FOLD_COUNTS_AQL:
                return [{"key": "k1", "mentionCount": 2}]
            if stmt == MOVE_MENTIONS_FOLD_AQL:
                return ["k1"]
            if stmt == MOVE_MENTIONS_FOLD_REMOVE_AQL:
                raise RuntimeError("fold remove boom")
            return []

        failing.execute_query = AsyncMock(side_effect=fail_remove)
        with pytest.raises(RuntimeError, match="fold remove boom"):
            await failing.move_named_entity_mentions(ORG, "loser", "winner", set_merged_from="loser")
        assert (MOVE_MENTIONS_FOLD_AQL, "txn-fail") in fail_txns
        assert (MOVE_MENTIONS_FOLD_REMOVE_AQL, "txn-fail") in fail_txns
        failing.rollback_transaction.assert_awaited_once_with("txn-fail")
        failing.commit_transaction.assert_not_awaited()

    async def test_postgres_move_sql_separates_target_locks_and_matches_collate(self) -> None:
        pg, tx = _pg(AsyncMock(return_value=0))
        with _in_org():
            async def one_batch(kind: str, sql: str, args: tuple[object, ...]) -> Any:  # noqa: ANN401
                if kind == "fetchrow":
                    return {"v": {"orgId": ORG, "mergedInto": None}}
                if kind == "fetch" and "move_named_entity_mentions_lock" in sql:
                    return [{"fi": "r1"}]
                if kind == "fetchval":
                    return 0
                return []

            pg_real, tx_real = _pg(one_batch)
            await pg_real.move_named_entity_mentions(ORG, "loser", "winner", set_merged_from="loser")
        lock_sql = tx_real.calls[1][1]
        assert "move_named_entity_mentions_lock" in lock_sql
        assert 'SELECT DISTINCT c.from_id COLLATE "C" AS fi' in lock_sql and "ORDER BY fi" in lock_sql
        move_sql = tx_real.calls[2][1]
        assert "target_locks AS" in move_sql and "FOR UPDATE OF d" in move_sql
        assert 'DISTINCT ON (d.from_coll COLLATE "C", d.from_id COLLATE "C")' in move_sql
        assert 'DISTINCT ON (b.from_coll COLLATE "C", b.from_id COLLATE "C", t.ekey COLLATE "C")' in move_sql
        assert 'ORDER BY b.from_coll COLLATE "C", b.from_id COLLATE "C", t.ekey COLLATE "C", b.ekey COLLATE "C"' in move_sql

    async def test_remove_named_entity_aliases_across_backends(self) -> None:
        arango = _arango([])
        await arango.remove_named_entity_aliases(ORG, "organization", "e1", ["Acme Co"], ["acme co"])
        assert arango.execute_query.await_args.args[0] == REMOVE_ALIAS_AQL
        assert "INTERSECTION" in REMOVE_ALIAS_AQL and "keptPairs" in REMOVE_ALIAS_AQL

        neo = _neo4j([{"removed": 1}])
        await neo.remove_named_entity_aliases(ORG, "organization", "e1", ["Acme Co"], ["acme co"])
        assert neo.execute_query.await_args.args[0] == REMOVE_ALIAS_CYPHER
        assert "ALIAS_OF" in REMOVE_ALIAS_CYPHER and "dropNorms" in REMOVE_ALIAS_CYPHER

        async def pg_handler(kind: str, sql: str, args: tuple[object, ...]) -> Any:  # noqa: ANN401
            if kind == "fetchrow":
                return {"doc": {"aliases": ["Native", "Acme Co"], "normalizedAliases": ["native", "acme co"]}}
            return "UPDATE 1"

        pg, tx = _pg(pg_handler)
        with _in_org():
            await pg.remove_named_entity_aliases(ORG, "organization", "e1", ["Acme Co"], [])
        assert "remove_named_entity_aliases_lock" in tx.calls[0][1]
        assert "remove_named_entity_aliases" in tx.calls[1][1]
        assert '"native"' in tx.calls[1][2][2] and "acme co" not in tx.calls[1][2][2]

    async def test_neo4j_move_and_unmerge_skip_same_as_on_only_merged_from(self) -> None:
        batches = [[{"id": "e1"}], []]

        async def answer(stmt: str, binds: dict[str, Any], transaction: str | None = None) -> list[dict[str, Any]]:
            if "RETURN count(t) AS n" in stmt:
                return [{"n": 1, "orgId": ORG, "mergedInto": None}]
            if stmt == MOVE_MENTIONS_FIND_CYPHER:
                return batches.pop(0)
            if stmt == MOVE_MENTIONS_CYPHER:
                return [{"moved": 1}]
            return []

        p = _neo4j()
        p.execute_query = AsyncMock(side_effect=answer)
        moved = await p.move_named_entity_mentions(ORG, "winner", "loser", set_merged_from=None, only_merged_from="loser")
        assert moved == 1
        stmts = [c.args[0] for c in p.execute_query.await_args_list]
        assert MOVE_SAME_AS_CYPHER not in stmts

    async def test_target_validation_refuses_missing_wrong_org_or_already_merged(self) -> None:
        for target in (None, {"orgId": "other", "mergedInto": None}, {"orgId": ORG, "mergedInto": "x"}):
            arango = _arango([target] if target is not None else [])
            with pytest.raises(ValueError):
                await arango.move_named_entity_mentions(ORG, "loser", "winner", set_merged_from="loser")
            assert arango.execute_query.await_count == 1

            neo = _neo4j([{"n": 0 if target is None else 1, **(target or {})}])
            with pytest.raises(ValueError):
                await neo.move_named_entity_mentions(ORG, "loser", "winner", set_merged_from="loser")
            assert neo.execute_query.await_count == 1

    async def test_postgres_move_folds_transfers_same_as_and_enforces_org(self) -> None:
        counts = [3, 0]

        async def handler(kind: str, sql: str, args: tuple[object, ...]) -> Any:  # noqa: ANN401
            if "move_named_entity_mentions_target" in sql:
                return {"v": {"orgId": ORG, "mergedInto": None}}
            if "move_named_entity_mentions_lock" in sql:
                return [{"fi": "r1"}]
            if "pipeshub:graph.move_named_entity_mentions */" in sql:
                return counts.pop(0)
            return "OK"

        pg, tx = _pg(handler)
        with pytest.raises(MissingOrgContext):
            await pg.move_named_entity_mentions(ORG, "a", "b", set_merged_from="a")
        with _in_org("other-org"), pytest.raises(OrgMismatch):
            await pg.move_named_entity_mentions(ORG, "a", "b", set_merged_from="a")

        with _in_org():
            moved = await pg.move_named_entity_mentions(ORG, "loser", "winner", set_merged_from="loser")
        assert moved == 3
        sqls = [c[1] for c in tx.calls]
        assert any("move_named_entity_mentions_target" in s and "FOR SHARE" in s for s in sqls)
        assert any(
            "fold_update" in s
            and "fold_provenance" in s
            and "f.dst_doc" in s
            and "f.src_doc" in s
            and "fold_delete" in s
            and "repoint_rows" in s
            for s in sqls
        )
        assert any("move_named_entity_same_as" in s for s in sqls)


class TestFlattenRedirectsAndMembership:
    async def test_flatten_redirects_validates_schema_and_updates_all_backends(self) -> None:
        arango = _arango([1, 1])
        with pytest.raises(SchemaValidationError):
            await arango.flatten_named_entity_redirects(ORG, "loser", 12345)  # type: ignore[arg-type]
        assert arango.execute_query.await_count == 0
        assert await arango.flatten_named_entity_redirects(ORG, "a", "a") == 0
        assert await arango.flatten_named_entity_redirects(ORG, "loser", "winner") == 2
        assert arango.execute_query.await_args.args[0] == FLATTEN_REDIRECTS_AQL

        neo = _neo4j([{"updated": 3}])
        assert await neo.flatten_named_entity_redirects(ORG, "loser", "winner") == 3
        assert neo.execute_query.await_args.args[0] == FLATTEN_REDIRECTS_CYPHER

        pg, tx = _pg(AsyncMock(return_value=4))
        with _in_org():
            assert await pg.flatten_named_entity_redirects(ORG, "loser", "winner") == 4
        assert "pipeshub:graph.flatten_named_entity_redirects" in tx.calls[0][1]

    async def test_membership_preserves_missing_entities_and_sorts_ids(self) -> None:
        rows = [{"id": "e1", "connectorIds": ["c2", "c1", ""], "recordGroupIds": ["g1"]}]
        for make, expected_stmt in ((_arango, MEMBERSHIP_AQL), (_neo4j, MEMBERSHIP_CYPHER)):
            p = make(rows)
            got = await p.get_named_entity_membership(ORG, ["e1", "e2", "e1"])
            assert got == {
                "e1": {"connectorIds": ["c1", "c2"], "recordGroupIds": ["g1"]},
                "e2": {"connectorIds": [], "recordGroupIds": []},
            }
            assert p.execute_query.await_args.args[0] == expected_stmt

        pg, tx = _pg(AsyncMock(return_value=[{"id": "e1", "v": {"connectorIds": ["c2", "c1"], "recordGroupIds": ["g1"]}}]))
        with _in_org():
            got_pg = await pg.get_named_entity_membership(ORG, ["e1", "e2"])
        assert got_pg == {
            "e1": {"connectorIds": ["c1", "c2"], "recordGroupIds": ["g1"]},
            "e2": {"connectorIds": [], "recordGroupIds": []},
        }
        assert "pipeshub:graph.get_named_entity_membership" in tx.calls[0][1]


class TestOrgLinksAndOrphanCleanup:
    async def test_sync_named_entity_org_links_validates_dedupes_and_prunes(self) -> None:
        links = [
            {"entityId": "e1", "organizationId": "o1", "normalizedName": "acme", "linkSource": "normalized_name"},
            {"entityId": "e1", "organizationId": "o1", "normalizedName": "acme", "linkSource": "normalized_name"},
        ]

        arango = _arango(["e1\x1fo1"])
        assert await arango.sync_named_entity_org_links(ORG, links, prune_entity_ids=["e1", "e2"]) == 1
        assert [c.args[0] for c in arango.execute_query.await_args_list] == [SYNC_SAME_AS_AQL, PRUNE_SAME_AS_AQL]

        neo = _neo4j([{"keepPairs": ["e1\x1fo1"]}])
        assert await neo.sync_named_entity_org_links(ORG, links, prune_entity_ids=["e1"]) == 1
        assert [c.args[0] for c in neo.execute_query.await_args_list] == [SYNC_SAME_AS_CYPHER, PRUNE_SAME_AS_CYPHER]

        async def pg_handler(kind: str, sql: str, args: tuple[object, ...]) -> Any:  # noqa: ANN401
            if "pipeshub:graph.sync_named_entity_org_links_lock" in sql:
                return [{"id": "e1"}]
            if "pipeshub:graph.sync_named_entity_org_links" in sql:
                return [{"from_id": "e1", "to_id": "o1"}]
            return "DELETE 0"

        pg, tx = _pg(pg_handler)
        with pytest.raises(MissingOrgContext):
            await pg.sync_named_entity_org_links(ORG, links)
        with _in_org():
            assert await pg.sync_named_entity_org_links(ORG, links, prune_entity_ids=["e1"]) == 1
        assert [c[0] for c in tx.calls] == ["fetch", "fetch", "execute"]
        assert "FOR UPDATE OF n" in tx.calls[0][1]
        assert "pipeshub:graph.sync_named_entity_org_links" in tx.calls[1][1]
        assert "pipeshub:graph.prune_named_entity_org_links" in tx.calls[2][1]
        assert tx.calls[2][2][3:] == (["e1"], ["o1"])

        # Prune-only call without valid links still acquires exclusive FOR UPDATE OF n lock in sorted id order.
        pg_prune, tx_prune = _pg(pg_handler)
        with _in_org():
            assert await pg_prune.sync_named_entity_org_links(ORG, [], prune_entity_ids=["e2", "e1"]) == 0
        assert [c[0] for c in tx_prune.calls] == ["fetch", "execute"]
        assert "pipeshub:graph.sync_named_entity_org_links_lock" in tx_prune.calls[0][1]
        assert "FOR UPDATE OF n" in tx_prune.calls[0][1]
        assert tx_prune.calls[0][2][2] == ["e1", "e2"]
        assert "pipeshub:graph.prune_named_entity_org_links" in tx_prune.calls[1][1]

        # Rejected links (missing from upserted CTE) are excluded from keep arrays when pruning.
        async def reject_all(kind: str, sql: str, args: tuple[object, ...]) -> Any:  # noqa: ANN401
            if kind == "fetch":
                return []
            return "DELETE 1"

        pg_rej, tx_rej = _pg(reject_all)
        with _in_org():
            assert await pg_rej.sync_named_entity_org_links(ORG, links, prune_entity_ids=["e1"]) == 0
        assert tx_rej.calls[-1][2][3:] == ([], [])

    async def test_read_linked_organizations_and_named_entities(self) -> None:
        org_row = {"entityId": "e1", "organizationId": "o1", "name": "Acme", "normalizedName": "acme"}
        ne_row = {"organizationId": "o1", "entityId": "e1", "kind": "organization", "name": "Acme", "normKey": "acme"}

        arango = _arango([org_row])
        assert await arango.get_linked_organizations_for_named_entities(ORG, ["e1"]) == [org_row]
        assert arango.execute_query.await_args.args[0] == LINKED_ORGS_AQL
        arango.execute_query.return_value = [ne_row]
        assert await arango.get_named_entities_for_organizations(ORG, ["o1"]) == [ne_row]
        assert arango.execute_query.await_args.args[0] == LINKED_NAMED_ENTITIES_AQL

        neo = _neo4j([org_row])
        assert await neo.get_linked_organizations_for_named_entities(ORG, ["e1"]) == [org_row]
        assert neo.execute_query.await_args.args[0] == LINKED_ORGS_CYPHER
        neo.execute_query.return_value = [ne_row]
        assert await neo.get_named_entities_for_organizations(ORG, ["o1"]) == [ne_row]
        assert neo.execute_query.await_args.args[0] == LINKED_NAMED_ENTITIES_CYPHER

        async def pg_handler(kind: str, sql: str, args: tuple[object, ...]) -> list[dict[str, Any]]:
            if "get_linked_organizations_for_named_entities" in sql:
                return [{"entity_id": "e1", "organization_id": "o1", "v": {"name": "Acme", "normalizedName": "acme"}}]
            return [{"organization_id": "o1", "entity_id": "e1", "v": {"kind": "organization", "name": "Acme", "normKey": "acme"}}]

        pg, tx = _pg(pg_handler)
        with _in_org():
            assert await pg.get_linked_organizations_for_named_entities(ORG, ["e1"]) == [org_row]
            assert await pg.get_named_entities_for_organizations(ORG, ["o1"]) == [ne_row]
        assert "isExternal' = 'true'::jsonb" in tx.calls[0][1]
        assert "isExternal' = 'true'::jsonb" in tx.calls[1][1]

    async def test_orphan_cleanup_removes_dangling_same_as_edges(self) -> None:
        arango = _arango(["e1"])
        arango.begin_transaction = AsyncMock(return_value="txn-orph")
        arango.commit_transaction = AsyncMock()
        arango.rollback_transaction = AsyncMock()
        deleted = await arango.delete_orphan_named_entities(ORG)
        assert deleted == ["e1"]
        stmts = [c.args[0] for c in arango.execute_query.await_args_list]
        assert DANGLING_SAME_AS_AQL in stmts
        assert SCAN_DANGLING_SAME_AS_AQL in stmts
        assert "DOCUMENT(e._from) == null" in DANGLING_SAME_AS_AQL
        arango.commit_transaction.assert_awaited_once_with("txn-orph")

        # Subsequent sweep cleans lingering dangling sameAs edges even when ORPHAN_AQL returns no new keys.
        arango_retry = _arango([])
        await arango_retry.delete_orphan_named_entities(ORG, entity_ids=["e1"])
        assert SCAN_DANGLING_SAME_AS_AQL in [c.args[0] for c in arango_retry.execute_query.await_args_list]

        pg, tx = _pg(AsyncMock(return_value=[{"id": "e1"}]))
        with _in_org():
            assert await pg.delete_orphan_named_entities(ORG) == ["e1"]
        assert "del_same_as" in tx.calls[0][1] and "s.coll = 'sameAs'" in tx.calls[0][1]

    async def test_restore_named_entity_mentions_replaces_edge_documents_across_backends(self) -> None:
        from app.schema.node_validator import SchemaValidationError

        edge = {
            "from_id": "r1",
            "from_collection": "records",
            "to_id": "e1",
            "to_collection": "namedEntities",
            "orgId": ORG,
            "createdAtTimestamp": 1,
            "updatedAtTimestamp": 2,
            "mentionCount": 2,
            "maxEvidence": None,
        }
        arango = _arango([1])
        arango.begin_transaction = AsyncMock(return_value="txn-restore")
        arango.commit_transaction = AsyncMock()
        arango.rollback_transaction = AsyncMock()
        assert await arango.restore_named_entity_mentions(ORG, [edge]) == 1
        stmt, binds = arango.execute_query.await_args.args[:2]
        assert stmt == RESTORE_MENTIONS_AQL
        assert 'REPLACE UNSET(doc, "_key")' in RESTORE_MENTIONS_AQL
        assert "maxEvidence" not in binds["edges"][0]["props"]
        assert arango.execute_query.await_args.kwargs.get("transaction") == "txn-restore"
        arango.commit_transaction.assert_awaited_once_with("txn-restore")

        neo = _neo4j([{"restored": 1}])
        assert await neo.restore_named_entity_mentions(ORG, [edge]) == 1
        assert neo.execute_query.await_args.args[0] == RESTORE_MENTIONS_CYPHER
        assert "SET e = row.props" in RESTORE_MENTIONS_CYPHER

        pg, tx = _pg(AsyncMock(return_value=1))
        with pytest.raises(MissingOrgContext):
            await pg.restore_named_entity_mentions(ORG, [edge])
        with _in_org("other-org"), pytest.raises(OrgMismatch):
            await pg.restore_named_entity_mentions(ORG, [edge])
        with _in_org(), pytest.raises(SchemaValidationError):
            await pg.restore_named_entity_mentions(ORG, [{**edge, "mentionCount": "bad"}])
        assert tx.calls == []
        with _in_org():
            assert await pg.restore_named_entity_mentions(ORG, [edge]) == 1
        assert "pipeshub:graph.restore_named_entity_mentions" in tx.calls[0][1]
        assert "DO UPDATE SET doc = EXCLUDED.doc" in tx.calls[0][1]
        assert "pg_advisory_xact_lock" in tx.calls[0][1]

        # Expected pre-state mismatch aborts restore before writing across Postgres, Arango and Neo4j.
        pg_mismatch, tx_mismatch = _pg(
            AsyncMock(return_value=[{"from_id": "r1", "to_id": "e1", "doc": {**edge, "mentionCount": 9}}]),
        )
        with _in_org(), pytest.raises(ValueError, match="cannot safely reconstruct"):
            await pg_mismatch.restore_named_entity_mentions(ORG, [edge], expected_edges=[edge])
        assert len(tx_mismatch.calls) == 1
        assert "restore_named_entity_mentions_verify" in tx_mismatch.calls[0][1]

        arango_mismatch = _arango([{**edge, "_from": "records/r1", "_to": "namedEntities/e1", "mentionCount": 9}])
        with pytest.raises(ValueError, match="cannot safely reconstruct"):
            await arango_mismatch.restore_named_entity_mentions(ORG, [edge], expected_edges=[edge])

        neo_mismatch = _neo4j([{"recordId": "r1", "entityId": "e1", "props": {**edge, "mentionCount": 9}}])
        with pytest.raises(ValueError, match="cannot safely reconstruct"):
            await neo_mismatch.restore_named_entity_mentions(ORG, [edge], expected_edges=[edge])

    async def test_replace_named_entity_values_rejects_mismatched_record_id_across_backends(self) -> None:
        bad_doc = {
            "id": "v1",
            "orgId": ORG,
            "recordId": "other-rec",
            "kind": "currency",
            "normKey": "usd:10",
            "name": "$10",
            "schemaVersion": 1,
            "mentionCount": 1,
            "maxEvidence": 0.9,
            "extractors": ["regex"],
            "extractedNames": ["$10"],
            "blockIndexes": [0],
            "blockIds": ["b0"],
            "extractorVersion": "1",
            "createdAtTimestamp": 1,
            "updatedAtTimestamp": 1,
        }
        arango = _arango()
        with pytest.raises(ValueError, match="record"):
            await arango.replace_named_entity_values("r1", [bad_doc])
        arango.execute_query.assert_not_awaited()

        neo = _neo4j()
        with pytest.raises(ValueError, match="record"):
            await neo.replace_named_entity_values("r1", [bad_doc])
        neo.execute_query.assert_not_awaited()

        pg, tx = _pg()
        with _in_org(), pytest.raises(ValueError, match="record"):
            await pg.replace_named_entity_values("r1", [bad_doc])
        assert tx.calls == []

    async def test_pair_evidence_passes_valid_entity_ids_independently_of_sample_rows(self) -> None:
        async def answer_arango(stmt: str, binds: dict[str, Any], transaction: str | None = None) -> list[dict[str, Any]]:
            if stmt == SHARED_RECORDS_AQL:
                return [{"leftId": "e1", "rightId": "e2", "recordId": "r1", "recordName": "Memo", "leftNames": ["Acme"], "rightNames": ["Acme Co"], "updatedAtTimestamp": 5}]
            return []

        arango = _arango()
        arango.execute_query = AsyncMock(side_effect=answer_arango)
        res = await arango.get_named_entity_pair_evidence(ORG, [("e1", "e2")])
        assert len(res) == 1
        assert [r["recordId"] for r in res[0]["sharedRecords"]] == ["r1"]

        async def handler_pg(kind: str, sql: str, args: tuple[object, ...]) -> list[dict[str, Any]]:
            if "get_named_entity_pair_evidence_shared" in sql:
                return [{"left_id": "e1", "right_id": "e2", "record_id": "r1", "v": {"recordName": "Memo", "leftNames": ["Acme"], "rightNames": ["Acme Co"]}}]
            return []

        pg, _ = _pg(handler_pg)
        with _in_org():
            res_pg = await pg.get_named_entity_pair_evidence(ORG, [("e1", "e2")])
        assert len(res_pg) == 1
        assert [r["recordId"] for r in res_pg[0]["sharedRecords"]] == ["r1"]
        assert pg._seen_isolations == [(None, "repeatable_read")]  # type: ignore[attr-defined]

    async def test_restore_expected_uses_dollar_pairs_single_txn_and_untransacted_per_batch_checks(self) -> None:
        def _make_edge(i: int) -> dict[str, Any]:
            return {
                "from_id": f"r{i}",
                "from_collection": "records",
                "to_id": "e1",
                "to_collection": "namedEntities",
                "orgId": ORG,
                "createdAtTimestamp": 1,
                "updatedAtTimestamp": 2,
                "mentionCount": 1,
                "extractors": ["llm"],
                "extractedNames": ["Acme"],
                "blockIndexes": [0],
                "blockIds": ["b0"],
            }

        edges = [_make_edge(i) for i in range(_EDGE_MOVE_BATCH + 5)]
        live_rows = [
            {"recordId": e["from_id"], "entityId": e["to_id"], "props": {k: v for k, v in e.items() if k not in ("from_id", "from_collection", "to_id", "to_collection")}}
            for e in edges
        ]
        neo_calls: list[tuple[str, str | None]] = []

        async def neo_exec(stmt: str, binds: dict[str, Any], transaction: str | None = None) -> list[dict[str, Any]]:
            if "UNWIND $pairs AS p" in stmt:
                assert "@pairs" not in stmt
                neo_calls.append(("verify", transaction))
                return [
                    r for r in live_rows
                    if {"recordId": r["recordId"], "entityId": r["entityId"]} in binds["pairs"]
                ]
            if stmt == RESTORE_MENTIONS_CYPHER:
                neo_calls.append(("write", transaction))
                return [{"restored": len(binds["edges"])}]
            return []

        neo = _neo4j()
        neo.execute_query = AsyncMock(side_effect=neo_exec)
        assert await neo.restore_named_entity_mentions(ORG, edges, expected_edges=edges) == _EDGE_MOVE_BATCH + 5
        assert neo.client.begin_transaction.await_count == 1
        assert neo.client.commit_transaction.await_count == 1
        assert neo_calls == [
            ("verify", "neo-txn"),
            ("write", "neo-txn"),
            ("write", "neo-txn"),
        ]

        # Untransacted Neo4j verifies expected edges immediately before each batch write.
        untransacted_calls: list[tuple[str, int, str | None]] = []

        async def neo_untransacted_exec(stmt: str, binds: dict[str, Any], transaction: str | None = None) -> list[dict[str, Any]]:
            if "UNWIND $pairs AS p" in stmt:
                untransacted_calls.append(("verify", len(binds["pairs"]), transaction))
                return [
                    r for r in live_rows
                    if {"recordId": r["recordId"], "entityId": r["entityId"]} in binds["pairs"]
                ]
            if stmt == RESTORE_MENTIONS_CYPHER:
                untransacted_calls.append(("write", len(binds["edges"]), transaction))
                return [{"restored": len(binds["edges"])}]
            return []

        neo_no_txn = _neo4j()
        neo_no_txn.client.opens_explicit_transaction = MagicMock(return_value=False)
        neo_no_txn.execute_query = AsyncMock(side_effect=neo_untransacted_exec)
        assert await neo_no_txn.restore_named_entity_mentions(ORG, edges, expected_edges=edges) == _EDGE_MOVE_BATCH + 5
        assert untransacted_calls == [
            ("verify", _EDGE_MOVE_BATCH, None),
            ("write", _EDGE_MOVE_BATCH, None),
            ("verify", 5, None),
            ("write", 5, None),
        ]

        # Untransacted Arango also verifies expected edges before each chunk write.
        arango_calls: list[tuple[str, int, str | None]] = []

        async def arango_untransacted_exec(stmt: str, binds: dict[str, Any], transaction: str | None = None) -> list[Any]:
            if "FOR p IN @pairs" in stmt:
                arango_calls.append(("verify", len(binds["pairs"]), transaction))
                return [
                    {"_from": f"records/{e['from_id']}", "_to": f"namedEntities/{e['to_id']}", **e}
                    for e in edges
                    if {"_from": f"records/{e['from_id']}", "_to": f"namedEntities/{e['to_id']}"} in binds["pairs"]
                ]
            if stmt == RESTORE_MENTIONS_AQL:
                arango_calls.append(("write", len(binds["edges"]), transaction))
                return [1] * len(binds["edges"])
            return []

        arango_no_txn = _arango()
        arango_no_txn.begin_transaction = None  # type: ignore[assignment]
        arango_no_txn.execute_query = AsyncMock(side_effect=arango_untransacted_exec)
        assert await arango_no_txn.restore_named_entity_mentions(ORG, edges, expected_edges=edges) == _EDGE_MOVE_BATCH + 5
        assert arango_calls == [
            ("verify", _EDGE_MOVE_BATCH, None),
            ("write", _EDGE_MOVE_BATCH, None),
            ("verify", 5, None),
            ("write", 5, None),
        ]

    async def test_alias_pairs_repair_comention_live_records_mentions_fallback_and_edge_created_at(self) -> None:
        assert "aliasPairs" in ALIAS_AQL and "@pairs" in REMOVE_ALIAS_AQL
        assert "isDeleted != true" in RECORD_COMENTIONS_AQL
        assert "isDeleted" in RECORD_COMENTIONS_CYPHER
        assert "e.extractedName" in MENTIONS_IN_RECORDS_AQL and "e.extractedName" in MENTIONS_IN_RECORDS_CYPHER
        assert "e.extractedName" in MENTIONS_FROM_RECORDS_AQL and "e.extractedName" in MENTIONS_FROM_RECORDS_CYPHER

        base_edge = {
            "orgId": ORG,
            "mentionCount": 2,
            "extractors": ["llm"],
            "extractedNames": ["Acme"],
            "blockIndexes": [0],
            "blockIds": ["b0"],
            "extractorVersion": "1",
            "createdAtTimestamp": 100,
            "updatedAtTimestamp": 200,
        }
        assert mention_edges_match(dict(base_edge), dict(base_edge), ORG) is True
        assert mention_edges_match({**base_edge, "createdAtTimestamp": 999}, dict(base_edge), ORG) is False
        assert mention_edges_match({**base_edge, "extractorVersion": "2"}, dict(base_edge), ORG) is False
        assert mention_edges_match({**base_edge, "migratedFrom": "legacy-1"}, dict(base_edge), ORG) is False
        assert mention_edges_match({**base_edge, "extraTag": "v2"}, dict(base_edge), ORG) is False

        from app.modules.named_entities.graph_ops import (
            repair_diverged_named_entity_aliases,
        )

        client = AsyncMock()
        client.ensure_persistent_index = AsyncMock(return_value=True)
        client.execute_aql = AsyncMock(side_effect=[
            [{"_key": "e1", "kind": "organization", "aliases": ["Acme"], "normalizedAliases": ["other"]}],
            [],
        ])
        assert await ensure_named_entity_indexes(client) is True
        client.execute_aql.assert_not_awaited()
        await repair_diverged_named_entity_aliases(client)
        aql_calls = client.execute_aql.await_args_list
        assert aql_calls[0].args[0] == FIND_UNPAIRED_ALIASES_AQL
        assert aql_calls[1].args[0] == REPAIR_ALIAS_PAIRS_AQL

    async def test_postgres_sync_org_links_rejects_state_drift_before_upsert_or_prune(self) -> None:
        async def drift_handler(kind: str, sql: str, args: tuple[object, ...]) -> list[dict[str, Any]]:
            if "sync_named_entity_org_links_lock" in sql:
                return [{"id": "e1", "name": "Acme", "aliases": ["Acme", "Beta"], "merged_into": None}]
            raise AssertionError(f"unexpected SQL after state drift: {sql}")

        pg, tx = _pg(drift_handler)
        with _in_org(), pytest.raises(NamedEntityStateChangedError):
            await pg.sync_named_entity_org_links(
                ORG,
                [{"entityId": "e1", "organizationId": "o1", "normalizedName": "acme", "linkSource": "normalized_name"}],
                prune_entity_ids=["e1"],
                expected_entity_states={"e1": {"name": "Acme", "aliases": []}},
            )
        assert len(tx.calls) == 1
        assert "sync_named_entity_org_links_lock" in tx.calls[0][1]

    async def test_additional_coderabbit_fixes_coverage(self) -> None:
        from app.modules.named_entities.graph_ops import _pair_legacy_aliases

        # 1. ensure_named_entity_indexes propagates ensure_unique_same_as failure (False),
        #    and ArangoHTTPProvider returns False without logging response bodies.
        fail_client = AsyncMock()
        fail_client.ensure_persistent_index = AsyncMock(
            side_effect=lambda col, fields, *args, **kwargs: not (col == SAME_AS and list(fields) == ["_from", "_to"]),
        )
        fail_client.execute_aql = AsyncMock(return_value=[])
        assert await ensure_named_entity_indexes(fail_client) is False

        arango_bad = _arango([])
        arango_bad.http_client.get_graph = AsyncMock(return_value={"graph": {"edgeDefinitions": "bad"}})
        assert await arango_bad._ensure_edge_definitions_up_to_date("kg") is False

        # 2. _pair_legacy_aliases & add_named_entity_aliases retain unpaired normalized keys;
        #    REMOVE_ALIAS_AQL matches normalized key unconditionally.
        pairs, aliases_out, norms_out = _pair_legacy_aliases("organization", ["Acme"], ["acme", "acme co"])
        assert pairs == [{"alias": "Acme", "normalized": "acme"}]
        assert aliases_out == ["Acme"] and norms_out == ["acme", "acme co"]
        assert "p.normalized NOT IN @normalized" in REMOVE_ALIAS_AQL

        arango_alias = _arango([])
        await arango_alias.add_named_entity_aliases(ORG, "organization", "e1", [], ["unpaired norm"])
        assert arango_alias.execute_query.await_args.args[1]["normalized"] == ["unpaired norm"]
        await arango_alias.remove_named_entity_aliases(ORG, "organization", "e1", ["A"] * 25, ["a"] * 25)
        assert len(arango_alias.execute_query.await_args.args[1]["normalized"]) == 25

        # 3. batch_delete_edges acquires mention lock in a separate statement before DELETE on PG.
        pg_del, tx_del = _pg(AsyncMock(return_value=1))
        with _in_org():
            deleted = await pg_del.batch_delete_edges(
                [{"from_collection": "records", "from_id": "r1", "to_collection": "namedEntities", "to_id": "e1"}],
                "mentionsEntity",
            )
        assert deleted == 1
        assert [c[0] for c in tx_del.calls] == ["execute", "fetchval"]
        assert "batch_delete_edges_lock" in tx_del.calls[0][1] and "pg_advisory_xact_lock" in tx_del.calls[0][1]
        assert "pg_advisory_xact_lock" not in tx_del.calls[1][1]

        # 4. restore_named_entity_mentions rejects unexpected live loser edge when expectedAbsent or unlisted.
        base_edge = {
            "from_id": "r1", "from_collection": "records", "to_id": "win", "to_collection": "namedEntities",
            "orgId": ORG, "createdAtTimestamp": 1, "updatedAtTimestamp": 2, "mentionCount": 1,
        }
        loser_write = {**base_edge, "to_id": "lose"}
        pg_unexp, _ = _pg(AsyncMock(return_value=[
            {"from_id": "r1", "to_id": "win", "doc": base_edge},
            {"from_id": "r1", "to_id": "lose", "doc": loser_write},
        ]))
        with _in_org(), pytest.raises(ValueError, match="cannot safely reconstruct"):
            await pg_unexp.restore_named_entity_mentions(
                ORG,
                [base_edge, loser_write],
                expected_edges=[base_edge, {"from_id": "r1", "from_collection": "records", "to_id": "lose", "to_collection": "namedEntities", "expectedAbsent": True}],
            )

        # 5. assemble_pair_evidence drops co-mentions from records no longer mentioning sampled entity via checkedKeys.
        ev = assemble_pair_evidence(
            [("a", "b")],
            [],
            [{"entityId": "a", "recordId": "r1", "names": ["A"]}, {"entityId": "b", "recordId": "r2", "names": ["B"]}],
            [
                {"recordId": "r1", "id": "p1", "kind": "person", "name": "Ada", "checkedKeys": []},
                {"recordId": "r2", "id": "p1", "kind": "person", "name": "Ada", "checkedKeys": ["b"]},
            ],
            5,
            5,
        )
        assert ev == []

        # 6. sync_org_links locks entity nodes on Neo4j & rejects drift before upsert/prune.
        neo_sync = _neo4j([{"id": "e1", "name": "Acme", "aliases": ["Changed"], "mergedInto": None}])
        with pytest.raises(NamedEntityStateChangedError):
            await neo_sync.sync_named_entity_org_links(
                ORG,
                [{"entityId": "e1", "organizationId": "o1", "normalizedName": "acme", "linkSource": "normalized_name"}],
                prune_entity_ids=["e1"],
                expected_entity_states={"e1": {"name": "Acme", "aliases": []}},
            )
        lock_cypher = neo_sync.execute_query.await_args_list[0].args[0]
        assert "SET n.orgId = n.orgId" in lock_cypher
        assert neo_sync.execute_query.await_count == 1

    async def test_arango_edge_def_failure_logs_no_response_body_and_neo_restore_locks_rels(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        resp = AsyncMock()
        resp.status = 500
        resp.text = AsyncMock(return_value="SENSITIVE_UPSTREAM_BODY_TEXT")
        ctx = AsyncMock()
        ctx.__aenter__ = AsyncMock(return_value=resp)
        ctx.__aexit__ = AsyncMock(return_value=None)
        arango = _arango([])
        arango.http_client.base_url = "http://localhost:8529"
        arango.http_client.database = "test_db"
        arango.http_client._get_headers = MagicMock(return_value={})
        session = MagicMock()
        session.post = MagicMock(return_value=ctx)
        arango.http_client._get_session = AsyncMock(return_value=session)
        arango.logger = logging.getLogger("tests.arango.edge_def_no_body")
        with caplog.at_level(logging.WARNING, logger=arango.logger.name):
            assert await arango._add_edge_definition(
                "kg",
                {"edge_collection": "sameAs", "from_vertex_collections": ["a"], "to_vertex_collections": ["b"]},
            ) is False
        assert "SENSITIVE_UPSTREAM_BODY_TEXT" not in caplog.text

        # Neo4j restore verify locks relationships with SET e.orgId = e.orgId before property compare.
        edge = {
            "from_id": "r1", "from_collection": "records", "to_id": "win", "to_collection": "namedEntities",
            "orgId": ORG, "createdAtTimestamp": 1, "updatedAtTimestamp": 2, "mentionCount": 1,
        }
        neo = _neo4j([{"recordId": "r1", "entityId": "win", "props": edge}])
        assert await neo.restore_named_entity_mentions(ORG, [edge], expected_edges=[edge]) == 0
        verify_cypher = neo.execute_query.await_args_list[0].args[0]
        assert "SET e.orgId = e.orgId" in verify_cypher
