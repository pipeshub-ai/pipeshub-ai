"""Unit tests for verified-email graph identity helpers and merge orchestration."""

import asyncio
import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.arango.arango_http_client import ArangoQueryError
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.org_scope import aql_user_in_org, cypher_user_in_org
from app.services.graph_db.neo4j import neo4j_provider as neo4j_module
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from app.services.graph_db.user_email_identity import (
    STUB_EDGE_COLLECTIONS,
    GraphUserEmailConflictError,
    classify_email_peer,
    graph_user_key,
    is_account_node,
    login_user_key,
    reads_changed_peers_again,
)


class TestClassifyEmailPeer:
    def test_same_graph_key_is_self(self):
        assert classify_email_peer("u1", "k1", {"id": "k1", "userId": "other"}) == "self"

    def test_same_user_id_is_self(self):
        assert classify_email_peer("u1", "k1", {"id": "k2", "userId": "u1"}) == "self"

    def test_mongo_object_id_other_user_is_login(self):
        peer = {"id": "stub-key", "userId": "507f1f77bcf86cd799439011"}
        assert classify_email_peer("aaaaaaaaaaaaaaaaaaaaaaaa", "keep", peer) == "login"

    def test_active_object_id_peer_is_login(self):
        peer = {"id": "n", "userId": "507f1f77bcf86cd799439011", "isActive": True}
        assert classify_email_peer("aaaaaaaaaaaaaaaaaaaaaaaa", "keep", peer) == "login"

    def test_object_id_peer_with_unknown_active_flag_is_still_login(self):
        peer = {"id": "n", "userId": "507f1f77bcf86cd799439011", "isActive": None}
        assert classify_email_peer("aaaaaaaaaaaaaaaaaaaaaaaa", "keep", peer) == "login"

    def test_inactive_stub_with_24_hex_connector_account_id_is_stub(self):
        # older Atlassian account ids look exactly like a Mongo ObjectId
        peer = {"id": "stub-uuid", "userId": "5b10ac8d82e05b22cc7d4ef5", "isActive": False}
        assert classify_email_peer("aaaaaaaaaaaaaaaaaaaaaaaa", "keep", peer) == "stub"

    def test_connector_source_id_is_stub(self):
        assert classify_email_peer("u1", "k1", {"id": "s1", "userId": "google-123"}) == "stub"

    def test_missing_user_id_is_stub(self):
        assert classify_email_peer("u1", "k1", {"id": "s1"}) == "stub"

    def test_graph_user_key_prefers_id(self):
        assert graph_user_key({"id": "a", "_key": "b"}) == "a"
        assert graph_user_key({"_key": "b"}) == "b"


class _Reads(list):
    """What each read of the users of an address answers, in order."""

    def __init__(self, *answers: list[dict]) -> None:
        super().__init__(answers)


async def _no_custom_source(query: str, *_: object, **__: object) -> list:
    """ArangoDB of an organization without a custom source: that question gets a plain no, any other read finds nothing."""
    return [False] if 'ingestMode == "push"' in query else []


async def _run_apply(provider, *, keep, peers, absorb_error=None, apps=None, in_all_team=(), changed=False, rollback_error=None, commit_error=None):
    provider.get_user_apps = apps if apps is not None else AsyncMock(return_value=[])
    provider.get_user_by_user_id = AsyncMock(return_value=keep)
    provider._list_graph_users_by_email = AsyncMock(side_effect=list(peers)) if isinstance(peers, _Reads) else AsyncMock(return_value=peers)
    provider._absorb_graph_user_stub = AsyncMock(side_effect=absorb_error)
    provider.begin_transaction = AsyncMock(return_value="txn")
    provider.commit_transaction = AsyncMock(side_effect=commit_error)
    provider.rollback_transaction = AsyncMock(side_effect=rollback_error)
    provider.batch_upsert_nodes = AsyncMock(return_value=True)
    provider.update_node_fields_if_match = AsyncMock(return_value=not changed)
    # What the graph answers about grants a custom source gave the peers: none.
    provider.client = MagicMock(execute_query=AsyncMock(return_value=[]))
    provider.http_client = MagicMock(execute_aql=AsyncMock(side_effect=_no_custom_source))
    provider.get_edge = AsyncMock(side_effect=lambda key, *_a, **_k: {"role": "READER"} if key in in_all_team else None)
    return await provider.apply_verified_user_email("aaaaaaaaaaaaaaaaaaaaaaaa", "org-1", "b@x.com")


class TestNeo4jApplyVerifiedUserEmail:
    def test_merges_stub_then_sets_email(self):
        async def _run() -> None:
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"}
            stub = {"id": "stub-key", "userId": "google-99"}
            result = await _run_apply(provider, keep=keep, peers=[keep, stub])
            assert result["email"] == "b@x.com"
            assert result["mergedStubKeys"] == ["stub-key"]
            provider._absorb_graph_user_stub.assert_awaited_once_with("keep-key", "stub-key", "txn")
            payload = provider.batch_upsert_nodes.await_args.args[0][0]
            assert payload["email"] == "b@x.com"
            assert payload["id"] == "keep-key"
            provider.commit_transaction.assert_awaited_once()

        asyncio.run(_run())

    def test_conflict_does_not_write(self):
        async def _run() -> None:
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"}
            other = {"id": "other-key", "userId": "507f1f77bcf86cd799439011"}
            with pytest.raises(GraphUserEmailConflictError):
                await _run_apply(provider, keep=keep, peers=[other])
            provider.begin_transaction.assert_not_called()

        asyncio.run(_run())

    def test_missing_login_user_returns_none(self):
        async def _run() -> None:
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            provider.get_user_by_user_id = AsyncMock(return_value=None)
            assert await provider.apply_verified_user_email("u1", "o1", "a@b.com") is None

        asyncio.run(_run())


class TestTheWriterKeepsOnlyTheOrgsOwnNode:
    """The verified-email write re-stamps the node it keeps into this org, so its user lookup matches the node's own org
    only (main's isolation rule), never another org's node through a membership edge."""

    def test_neo4j_matches_the_nodes_own_org(self) -> None:
        async def _run() -> None:
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            provider.client = MagicMock(execute_query=AsyncMock(return_value=[]))
            assert await provider.apply_verified_user_email("u1", "org-1", "a@b.com") is None
            query = provider.client.execute_query.await_args.args[0]
            assert cypher_user_in_org("u", "$org_id") in query and "BELONGS_TO" not in query

        asyncio.run(_run())

    def test_arango_matches_the_nodes_own_org(self) -> None:
        async def _run() -> None:
            provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
            provider.http_client = MagicMock(execute_aql=AsyncMock(return_value=[]))
            assert await provider.apply_verified_user_email("u1", "org-1", "a@b.com") is None
            query = provider.http_client.execute_aql.await_args.args[0]
            assert aql_user_in_org("user", "@org_id") in query and "belongsTo" not in query

        asyncio.run(_run())


class TestArangoApplyVerifiedUserEmail:
    def test_merges_stub_then_sets_email(self):
        async def _run() -> None:
            provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
            keep = {"_key": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"}
            stub = {"id": "stub-key", "userId": "google-99"}
            result = await _run_apply(provider, keep=keep, peers=[stub])
            assert result["mergedStubKeys"] == ["stub-key"]
            provider._absorb_graph_user_stub.assert_awaited_once()
            assert provider.batch_upsert_nodes.await_args.args[1] == CollectionNames.USERS.value

        asyncio.run(_run())

    def test_conflict_does_not_write(self):
        async def _run() -> None:
            provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
            keep = {"_key": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"}
            other = {"id": "other-key", "userId": "507f1f77bcf86cd799439011"}
            with pytest.raises(GraphUserEmailConflictError):
                await _run_apply(provider, keep=keep, peers=[other])
            provider.begin_transaction.assert_not_called()

        asyncio.run(_run())

    def test_failed_write_rolls_back(self):
        async def _run() -> None:
            provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
            keep = {"_key": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"}
            stub = {"id": "stub-key", "userId": "google-99"}
            with pytest.raises(RuntimeError):
                await _run_apply(
                    provider, keep=keep, peers=[stub], absorb_error=RuntimeError("boom")
                )
            provider.rollback_transaction.assert_awaited_once()
            provider.commit_transaction.assert_not_called()

        asyncio.run(_run())


class TestNeo4jFailureAndSelfOnly:
    def test_failed_write_rolls_back(self):
        async def _run() -> None:
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"}
            stub = {"id": "stub-key", "userId": "google-99"}
            with pytest.raises(RuntimeError):
                await _run_apply(
                    provider, keep=keep, peers=[keep, stub], absorb_error=RuntimeError("boom")
                )
            provider.rollback_transaction.assert_awaited_once()
            provider.commit_transaction.assert_not_called()

        asyncio.run(_run())

    def test_only_the_login_has_the_email_so_nothing_is_absorbed(self):
        async def _run() -> None:
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"}
            result = await _run_apply(provider, keep=keep, peers=[keep])
            assert result["mergedStubKeys"] == []
            provider._absorb_graph_user_stub.assert_not_called()
            assert provider.batch_upsert_nodes.await_args.args[0][0]["email"] == "b@x.com"

        asyncio.run(_run())

    def test_several_stubs_with_the_email_are_all_absorbed(self):
        async def _run() -> None:
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"}
            stubs = [{"id": "s1", "userId": "jira-1"}, {"id": "s2", "userId": "google-2"}]
            result = await _run_apply(provider, keep=keep, peers=[keep, *stubs])
            assert result["mergedStubKeys"] == ["s1", "s2"]
            assert provider._absorb_graph_user_stub.await_count == 2

        asyncio.run(_run())


class TestEmailLookupStaysInsideTheOrg:
    def test_neo4j_lookup_filters_on_org_and_email(self):
        async def _run() -> None:
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            provider.client = MagicMock()
            provider.client.execute_query = AsyncMock(return_value=[])

            await provider._list_graph_users_by_email("new@email.com", "org-1")

            query = provider.client.execute_query.await_args.args[0]
            params = provider.client.execute_query.await_args.kwargs["parameters"]
            assert "u.orgId = $org_id" in query
            assert "toLower(u.email) = toLower($email)" in query
            assert params == {"email": "new@email.com", "org_id": "org-1"}

        asyncio.run(_run())

    def test_arango_lookup_filters_on_org_and_email(self):
        async def _run() -> None:
            provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
            provider.http_client = MagicMock()
            provider.http_client.execute_aql = AsyncMock(return_value=[])

            await provider._list_graph_users_by_email("new@email.com", "org-1")

            query = provider.http_client.execute_aql.await_args.args[0]
            bind_vars = provider.http_client.execute_aql.await_args.kwargs["bind_vars"]
            assert "user.orgId == @org_id" in query
            assert "LOWER(user.email) == LOWER(@email)" in query
            assert bind_vars == {"email": "new@email.com", "org_id": "org-1"}

        asyncio.run(_run())


class TestMergedConnectorsAreReportedForCacheInvalidation:
    @pytest.mark.parametrize(
        ("provider_cls", "keep"),
        [
            (Neo4jProvider, {"id": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"}),
            (ArangoHTTPProvider, {"_key": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"}),
        ],
    )
    def test_reports_connectors_of_every_merged_stub_read_before_the_stub_is_deleted(
        self, provider_cls, keep
    ):
        async def _run() -> None:
            provider = provider_cls(logger=MagicMock(), config_service=MagicMock())
            order: list[str] = []

            async def apps(key):
                order.append(f"apps:{key}")
                return {
                    "stub-1": [{"id": "conn-b"}, {"_key": "conn-a"}],
                    "stub-2": [{"id": "conn-a"}, {}],
                }[key]

            result = await _run_apply(
                provider,
                keep=keep,
                peers=[
                    {"id": "stub-1", "userId": "jira-1"},
                    {"id": "stub-2", "userId": "google-2"},
                ],
                apps=apps,
                absorb_error=lambda *_: order.append("absorb"),
            )

            assert result["connectorIds"] == ["conn-a", "conn-b"]
            assert order == ["apps:stub-1", "apps:stub-2", "absorb", "absorb"]

        asyncio.run(_run())

    def test_connector_lookup_failure_does_not_block_the_merge(self):
        async def _run() -> None:
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            result = await _run_apply(
                provider,
                keep={"id": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"},
                peers=[{"id": "stub-1", "userId": "jira-1"}],
                apps=AsyncMock(side_effect=RuntimeError("graph down")),
            )

            assert result["mergedStubKeys"] == ["stub-1"]
            assert result["connectorIds"] == []
            provider.commit_transaction.assert_awaited_once()

        asyncio.run(_run())

    def test_no_stubs_means_no_connectors(self):
        async def _run() -> None:
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "userId": "aaaaaaaaaaaaaaaaaaaaaaaa"}
            result = await _run_apply(provider, keep=keep, peers=[keep])
            assert result["connectorIds"] == []

        asyncio.run(_run())


@pytest.mark.usefixtures("arango_grant_locks_off")
class TestStubEdgesMoveOntoTheLogin:
    def test_neo4j_moves_allowed_edges_skips_others_and_deletes_the_stub(self):
        async def _run() -> None:
            permission_rel = neo4j_module.EDGE_COLLECTION_TO_RELATIONSHIP[
                CollectionNames.PERMISSION.value
            ]
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            provider.client = MagicMock()
            provider.client.execute_query = AsyncMock(
                side_effect=[[{"rel_type": "SOME_CONNECTOR_ONLY_REL"}], *[None] * 12]
            )
            provider.delete_nodes = AsyncMock(return_value=True)

            await provider._absorb_graph_user_stub("keep-key", "stub-key", "txn")

            calls = provider.client.execute_query.await_args_list
            # One lookup for types that are not moved, then one statement per
            # edge type and direction, however many edges the stub has.
            assert len(calls) == 1 + 2 * len(STUB_EDGE_COLLECTIONS)
            assert permission_rel in calls[0].kwargs["parameters"]["allowed_rels"]
            assert "SOME_CONNECTOR_ONLY_REL" not in calls[0].kwargs["parameters"]["allowed_rels"]
            assert all("SOME_CONNECTOR_ONLY_REL" not in c.args[0] for c in calls[1:])
            provider.logger.warning.assert_called_once()
            for call in calls[1:]:
                assert call.kwargs["parameters"]["stub_key"] == "stub-key"
                assert call.kwargs["parameters"]["keep_key"] == "keep-key"
                assert call.kwargs["txn_id"] == "txn"
            provider.delete_nodes.assert_awaited_once_with(
                ["stub-key"], CollectionNames.USERS.value, transaction="txn"
            )

        asyncio.run(_run())

    def test_neo4j_statement_identity_follows_the_edge_type(self):
        move = Neo4jProvider._move_stub_edges_query

        auth = move("AUTHENTICATED_AS", ("connectorId",), outgoing=False, keeps_stronger_role=False)
        assert "MERGE (n)-[nr:AUTHENTICATED_AS {connectorId: identity_connectorId}]->(keep)" in auth
        assert "coalesce(r.connectorId, '') AS identity_connectorId" in auth

        entity = move("ENTITYRELATIONS", ("edgeType",), outgoing=True, keeps_stronger_role=False)
        assert "MERGE (keep)-[nr:ENTITYRELATIONS {edgeType: identity_edgeType}]->(n)" in entity

        drive = move("USER_DRIVE_RELATION", (), outgoing=True, keeps_stronger_role=False)
        assert "MERGE (keep)-[nr:USER_DRIVE_RELATION]->(n)" in drive
        assert "identity_" not in drive

    def test_neo4j_statement_reads_the_stub_on_the_correct_side(self):
        move = Neo4jProvider._move_stub_edges_query
        outgoing = move("BELONGS_TO", (), outgoing=True, keeps_stronger_role=False)
        incoming = move("BELONGS_TO", (), outgoing=False, keeps_stronger_role=False)
        assert "MATCH (old:User {id: $stub_key})-[r:BELONGS_TO]->(n)" in outgoing
        assert "MATCH (n)-[r:BELONGS_TO]->(old:User {id: $stub_key})" in incoming
        for query in (outgoing, incoming):
            assert "n <> old" in query
            assert "coalesce(n.id, '') <> $keep_key" in query
            assert "ON CREATE SET nr = props" in query

    def test_neo4j_only_permission_edges_keep_the_stronger_role(self):
        move = Neo4jProvider._move_stub_edges_query
        permission = move("PERMISSION", (), outgoing=True, keeps_stronger_role=True)
        assert "ORDER BY coalesce($role_rank[toUpper(toString(r.role))], 0) DESC" in permission
        assert "ON MATCH SET nr += CASE WHEN" in permission

        other = move("BELONGS_TO", (), outgoing=True, keeps_stronger_role=False)
        assert "ON MATCH" not in other
        assert "ORDER BY" not in other

    def test_neo4j_absorb_asks_only_the_permission_statements_to_rank_roles(self):
        async def _run() -> None:
            permission_rel = neo4j_module.EDGE_COLLECTION_TO_RELATIONSHIP[
                CollectionNames.PERMISSION.value
            ]
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            provider.client = MagicMock()
            provider.client.execute_query = AsyncMock(return_value=[])
            provider.delete_nodes = AsyncMock(return_value=True)

            await provider._absorb_graph_user_stub("keep-key", "stub-key", None)

            statements = [c.args[0] for c in provider.client.execute_query.await_args_list[1:]]
            ranked = [s for s in statements if "ON MATCH SET" in s]
            assert len(ranked) == 2
            assert all(f"[r:{permission_rel}]" in s for s in ranked)
            params = provider.client.execute_query.await_args_list[1].kwargs["parameters"]
            assert params["role_rank"]["OWNER"] > params["role_rank"]["WRITER"] > params["role_rank"]["READER"]

        asyncio.run(_run())

    def test_arango_entity_relations_dedupe_per_edge_type(self):
        async def _run() -> None:
            provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
            provider.http_client = MagicMock()
            provider.http_client.execute_aql = AsyncMock(return_value=[])
            provider.delete_nodes = AsyncMock(return_value=True)

            await provider._absorb_graph_user_stub("keep-key", "stub-key", "txn")

            collection = CollectionNames.ENTITY_RELATIONS.value
            queries = [c.args[0] for c in provider.http_client.execute_aql.await_args_list]
            move = next(q for q in queries if "INSERT" in q and f"INTO {collection}" in q)
            assert "other.edgeType == e.edgeType" in move

        asyncio.run(_run())

    def test_arango_authenticated_as_moves_in_place_so_it_keeps_its_connector_key(self):
        async def _run() -> None:
            provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
            provider.http_client = MagicMock()
            provider.http_client.execute_aql = AsyncMock(return_value=[])
            provider.delete_nodes = AsyncMock(return_value=True)

            await provider._absorb_graph_user_stub("keep-key", "stub-key", "txn")

            queries = [c.args[0] for c in provider.http_client.execute_aql.await_args_list]
            link = CollectionNames.AUTHENTICATED_AS.value
            # a copy under a new key would escape remove_authenticated_as, which finds the link by its connector id
            assert not any("INSERT" in q and f"INTO {link}" in q for q in queries)
            update = next(q for q in queries if "UPDATE e WITH" in q and f"IN {link}" in q)
            assert "_from: newFrom, _to: newTo" in update and "UNSET" not in update
            for collection in STUB_EDGE_COLLECTIONS:
                if collection != link:
                    move = next(q for q in queries if "INSERT" in q and f"INTO {collection}" in q)
                    assert "connectorId" not in move

        asyncio.run(_run())

    def test_arango_rewrites_every_stub_edge_collection_then_deletes_the_stub(self):
        async def _run() -> None:
            provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
            provider.http_client = MagicMock()
            provider.http_client.execute_aql = AsyncMock(return_value=[])
            provider.delete_nodes = AsyncMock(return_value=True)

            await provider._absorb_graph_user_stub("keep-key", "stub-key", "txn")

            queries = [c.args[0] for c in provider.http_client.execute_aql.await_args_list]
            # Insert + cleanup per collection, plus the PERMISSION role upgrade.
            assert len(queries) == 2 * len(STUB_EDGE_COLLECTIONS) + 1
            for collection in STUB_EDGE_COLLECTIONS:
                expected = 3 if collection == CollectionNames.PERMISSION.value else 2
                assert sum(f"IN {collection}" in q for q in queries) == expected
            assert CollectionNames.USER_DRIVE_RELATION.value in STUB_EDGE_COLLECTIONS
            assert CollectionNames.AUTHENTICATED_AS.value in STUB_EDGE_COLLECTIONS
            assert CollectionNames.ENTITY_RELATIONS.value in STUB_EDGE_COLLECTIONS
            move_call = next(
                c for c in provider.http_client.execute_aql.await_args_list if "INSERT" in c.args[0]
            )
            assert move_call.kwargs["bind_vars"] == {
                "stub_id": "users/stub-key",
                "keep_id": "users/keep-key",
            }
            provider.delete_nodes.assert_awaited_once_with(
                ["stub-key"], CollectionNames.USERS.value, transaction="txn"
            )

        asyncio.run(_run())

    def test_arango_only_permission_upgrades_an_existing_edge_to_the_stronger_role(self):
        async def _run() -> None:
            provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
            provider.http_client = MagicMock()
            provider.http_client.execute_aql = AsyncMock(return_value=[])
            provider.delete_nodes = AsyncMock(return_value=True)

            await provider._absorb_graph_user_stub("keep-key", "stub-key", "txn")

            calls = provider.http_client.execute_aql.await_args_list
            upgrades = [c for c in calls if "UPDATE other" in c.args[0]]
            assert len(upgrades) == 1
            assert f"IN {CollectionNames.PERMISSION.value}" in upgrades[0].args[0]
            assert upgrades[0].kwargs["bind_vars"]["role_rank"]["OWNER"] == 6
            assert upgrades[0].kwargs["bind_vars"]["stub_id"] == "users/stub-key"
            assert calls[0] is upgrades[0]

        asyncio.run(_run())


class TestARemovedAccountIsNoStub:
    """A removed account that still holds the address is not merged into the account the address is verified for: it
    keeps what it had, for its own purge, and gives up only the address."""

    @pytest.mark.parametrize("provider_cls", [Neo4jProvider, ArangoHTTPProvider])
    @pytest.mark.parametrize("mark", [
        {"kind": "human"}, {"connectorStub": False}, {"defaultKnowledgeBaseId": "kb"}, {"id": login_user_key("org-1", "c" * 24)}, {"id": "older"},
    ])
    def test_it_gives_up_the_address_only(self, provider_cls, mark) -> None:
        async def _run() -> None:
            provider = provider_cls(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "_key": "keep-key", "userId": "a" * 24}
            removed = {"id": "removed-key", "userId": "c" * 24, "email": "B@x.com", "isActive": False, **mark}
            stub = {"id": "stub-key", "userId": "google-99", "isActive": False}
            result = await _run_apply(provider, keep=keep, peers=[removed, stub], in_all_team=("older",))
            assert result["mergedStubKeys"] == ["stub-key"]
            provider._absorb_graph_user_stub.assert_awaited_once_with("keep-key", "stub-key", "txn")
            # Only while it is still removed and at that address.
            provider.update_node_fields_if_match.assert_awaited_once_with(
                removed["id"], CollectionNames.USERS.value, {"email": f"removed+{'c' * 24}@removed.invalid"},
                {"email": "B@x.com", "isActive": False}, "txn",
            )

        asyncio.run(_run())

    def test_neo4j_gives_the_address_up_and_moves_it_in_one_real_transaction(self) -> None:
        """Also with NEO4J_EXPLICIT_TRANSACTIONS=false: an address given up by itself is not found by the next try."""

        async def _run() -> None:
            provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
            removed = {"id": "removed-key", "userId": "c" * 24, "email": "b@x.com", "isActive": False, "kind": "human"}
            await _run_apply(provider, keep={"id": "keep-key", "userId": "a" * 24}, peers=[removed])
            assert provider.begin_transaction.await_args.kwargs == {"explicit": True}

        asyncio.run(_run())

    @pytest.mark.parametrize("provider_cls", [Neo4jProvider, ArangoHTTPProvider])
    @pytest.mark.parametrize("rollback_error", [None, ValueError("already closed")])
    def test_a_cancelled_write_closes_its_transaction(self, provider_cls, rollback_error: Exception | None) -> None:
        async def _run() -> None:
            provider = provider_cls(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "_key": "keep-key", "userId": "a" * 24}
            stub = {"id": "stub-key", "_key": "stub-key", "userId": "google-99"}
            with pytest.raises(asyncio.CancelledError):
                await _run_apply(
                    provider, keep=keep, peers=[keep, stub], absorb_error=asyncio.CancelledError(), rollback_error=rollback_error,
                )
            provider.rollback_transaction.assert_awaited_once_with("txn")
            provider.commit_transaction.assert_not_awaited()

        asyncio.run(_run())

    @pytest.mark.parametrize("provider_cls", [Neo4jProvider, ArangoHTTPProvider])
    def test_a_changed_peer_is_not_read_again_while_the_first_transaction_may_be_open(self, provider_cls) -> None:
        async def _run() -> None:
            provider = provider_cls(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "_key": "keep-key", "userId": "a" * 24}
            removed = {"id": "removed-key", "userId": "c" * 24, "email": "b@x.com", "isActive": False, "kind": "human"}
            with pytest.raises(OSError, match="store down"):
                await _run_apply(provider, keep=keep, peers=[removed], changed=True, rollback_error=OSError("store down"))
            provider.begin_transaction.assert_awaited_once()

        asyncio.run(_run())

    @pytest.mark.parametrize("provider_cls", [Neo4jProvider, ArangoHTTPProvider])
    @pytest.mark.parametrize("then", ["active again", "moved away", "changes again"])
    def test_one_restored_or_moved_meanwhile_keeps_its_address_and_is_judged_once_more(self, provider_cls, then: str) -> None:
        async def _run() -> None:
            provider = provider_cls(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "_key": "keep-key", "userId": "a" * 24}
            removed = {"id": "removed-key", "userId": "c" * 24, "email": "b@x.com", "isActive": False, "kind": "human"}
            stub = {"id": "stub-key", "userId": "google-99"}
            again = {"active again": [{**removed, "isActive": True}, stub], "moved away": [stub], "changes again": [removed, stub]}[then]
            peers = _Reads([removed, stub], again)
            if then == "moved away":
                result = await _run_apply(provider, keep=keep, peers=peers, changed=True)
                assert result["mergedStubKeys"] == ["stub-key"]
                provider.commit_transaction.assert_awaited_once_with("txn")
            else:
                with pytest.raises(GraphUserEmailConflictError):
                    await _run_apply(provider, keep=keep, peers=peers, changed=True)
                # Nor is a stub merged: Neo4j can run without transactions, and then nothing takes that back.
                provider._absorb_graph_user_stub.assert_not_called()
                provider.batch_upsert_nodes.assert_not_called()
                provider.commit_transaction.assert_not_called()
            assert provider._list_graph_users_by_email.await_count == 2
            assert provider.rollback_transaction.await_count == (2 if then == "changes again" else 1)

        asyncio.run(_run())

    @pytest.mark.parametrize("at", ["write", "commit"])
    def test_a_write_conflict_is_not_read_again_while_the_first_transaction_may_be_open(self, at: str) -> None:
        async def _run() -> None:
            provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "_key": "keep-key", "userId": "a" * 24}
            stub = {"id": "stub-key", "userId": "google-99"}
            conflict = ArangoQueryError("update", 409, '{"errorNum": 1200, "errorMessage": "write-write conflict"}')
            down = OSError("store down")
            if at == "write":
                with pytest.raises(OSError, match="store down"):
                    await _run_apply(provider, keep=keep, peers=[stub], absorb_error=conflict, rollback_error=down)
                provider.begin_transaction.assert_awaited_once()
            else:  # the refused commit closed it: nothing is left to roll back, and nothing holds a lock
                result = await _run_apply(provider, keep=keep, peers=[stub], commit_error=[conflict, None], rollback_error=down)
                assert result["mergedStubKeys"] == ["stub-key"]

        asyncio.run(_run())

    @pytest.mark.parametrize("conflicts", [1, 2])
    def test_a_write_conflict_with_another_writer_is_read_once_more_too(self, conflicts: int) -> None:
        async def _run() -> None:
            provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
            keep = {"id": "keep-key", "_key": "keep-key", "userId": "a" * 24}
            stub = {"id": "stub-key", "userId": "google-99"}
            conflict = ArangoQueryError("update", 409, '{"errorNum": 1200, "errorMessage": "write-write conflict"}')
            absorb = [conflict] * conflicts + [None]
            if conflicts == 1:
                assert (await _run_apply(provider, keep=keep, peers=[stub], absorb_error=absorb))["mergedStubKeys"] == ["stub-key"]
            else:
                with pytest.raises(GraphUserEmailConflictError):
                    await _run_apply(provider, keep=keep, peers=[stub], absorb_error=absorb)
            assert provider._list_graph_users_by_email.await_count == 2
            assert provider.rollback_transaction.await_count == conflicts

        asyncio.run(_run())

    def test_every_store_reads_changed_peers_again(self) -> None:
        for cls in (Neo4jProvider, ArangoHTTPProvider, PostgresGraphProvider):
            layers = [cls.apply_verified_user_email]
            inspect.unwrap(layers[0], stop=lambda f, layers=layers: layers.append(f) or False)
            assert reads_changed_peers_again(AsyncMock()).__code__ in {f.__code__ for f in layers}, cls.__name__

    def test_an_unreadable_membership_is_no_answer(self) -> None:
        provider = MagicMock(get_edge=AsyncMock(side_effect=RuntimeError("graph down")))
        with pytest.raises(RuntimeError):
            asyncio.run(is_account_node(provider, "org-1", {"id": "older", "userId": "u"}))
        assert provider.get_edge.await_args.kwargs["raise_on_error"] is True
