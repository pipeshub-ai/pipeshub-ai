"""``get_permitted_entity_records`` on both providers (KG-11, KG-37, KG-38):
the permission check runs in the query over one window of the newest
candidates and stops at the limit.

The client is mocked, so these pin the query shape, binds and result
handling; ``tests/integration/graph_db/test_entity_candidates_real_backends.py``
runs the queries against real servers.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.utils import PermittedEntityRows
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.settle import SETTLE_S

TOPIC_REF = {"id": "t1", "type": "topic", "connectorIds": ["c1"]}
RECORD_REF = {"id": "r1", "type": "record", "connectorIds": ["c1"]}
KWARGS = {"app_level_connector_ids": ["kb"], "limit_per_entity": 2, "offset": 20, "window": 180}


def _neo4j(rows: list | Exception) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = (
        AsyncMock(side_effect=rows) if isinstance(rows, Exception) else AsyncMock(return_value=rows)
    )
    return p


def _arango(rows: list | Exception) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.execute_query = (
        AsyncMock(side_effect=rows) if isinstance(rows, Exception) else AsyncMock(return_value=rows)
    )
    return p


def _call(p: Neo4jProvider | ArangoHTTPProvider) -> AsyncMock:
    return p.client.execute_query if isinstance(p, Neo4jProvider) else p.execute_query


class TestNeo4jQuery:
    async def test_window_is_sorted_then_walked_with_the_grants(self) -> None:
        p = _neo4j([])
        await p.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **KWARGS)
        query = p.client.execute_query.call_args.args[0]
        assert query.index("LIMIT $scan_cap") < query.index("ORDER BY") < query.index("SKIP $offset LIMIT $window")
        assert query.index("SKIP $offset LIMIT $window") < query.index("UNWIND range(0, size(win) - 1) AS pos")
        assert "rec.connectorId IN $app_level_connector_ids" in query
        assert "(a:Anyone)" not in query  # "anyone" shares grant no access (#3691)
        assert "permission_role IS NOT NULL" in query
        assert query.index("UNWIND range(0, size(win) - 1)") < query.index("LIMIT $limit")

    async def test_binds_and_server_timeout(self) -> None:
        p = _neo4j([])
        await p.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", timeout_seconds=3.5, **KWARGS)
        kwargs = p.client.execute_query.call_args.kwargs
        params = kwargs["parameters"]
        assert (params["user_key"], params["offset"], params["window"], params["limit"]) == ("ukey", 20, 180, 2)
        assert params["app_level_connector_ids"] == ["kb"]
        assert kwargs["timeout"] == 3.5

    async def test_record_refs_only_have_a_first_window(self) -> None:
        p = _neo4j([])
        await p.get_permitted_entity_records([RECORD_REF], "org1", "ukey", **KWARGS)
        query = p.client.execute_query.call_args.args[0]
        assert "WHERE $offset = 0 AND" in query


class TestArangoQuery:
    async def test_window_is_sorted_then_walked_with_the_grants(self) -> None:
        p = _arango([])
        await p.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **KWARGS)
        query = p.execute_query.await_args.args[0]
        assert query.index("LIMIT @scan_cap") < query.index("SORT") < query.index("LIMIT @offset, @window")
        # The role subquery runs only for rows an app-level grant does not admit, and sits one subquery deep (planning time).
        assert query.index("FILTER NOT (rec.connectorId IN @app_level_connector_ids)") < query.index("LET permission_role")
        assert query.index('FILTER role != null AND role != ""') < query.index("LIMIT @limit", query.index("LET checked_hits"))
        assert query.count("LET permission_role") == 1
        assert "FOR needed IN" not in query
        assert "FOR a IN anyone" not in query  # "anyone" shares grant no access (#3691)
        assert "FOR hit IN APPEND(app_hits, checked_hits)" in query

    async def test_binds_and_server_timeout(self) -> None:
        p = _arango([])
        await p.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", timeout_seconds=3.5, **KWARGS)
        call = p.execute_query.await_args
        binds = call.kwargs["bind_vars"]
        # The first chunk of the window; an empty answer ends the walk.
        assert (binds["user_key"], binds["offset"], binds["window"], binds["limit"]) == ("ukey", 20, 100, 2)
        assert 0 < call.kwargs["timeout_seconds"] <= 3.5
        assert p.execute_query.await_count == 1

    async def test_the_window_is_walked_in_chunks_until_the_limit(self) -> None:
        """AQL runs a subquery for every row of a block before a later LIMIT,
        so the window goes in chunks that stop once the limit is met."""
        p = _arango([])
        p.execute_query = AsyncMock(side_effect=[
            [{"id": "t1", "hits": [], "window_size": 100, "capped": False}],
            [{"id": "t1", "hits": [{"pos": 3, "row": {"_key": "a"}}, {"pos": 9, "row": {"_key": "b"}}],
              "window_size": 80, "capped": True}],
        ])
        out = await p.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **{**KWARGS, "window": 400})
        rows = out[("topic", "t1")]
        assert [r["_key"] for r in rows] == ["a", "b"]
        assert rows.examined == 110 and rows.capped is True
        offsets = [c.kwargs["bind_vars"]["offset"] for c in p.execute_query.await_args_list]
        assert offsets == [20, 120]

    async def test_every_chunk_is_planned_once(self) -> None:
        """Comparing alternative plans of the role check took most of each chunk's time (half a second to
        milliseconds of execution), which a person with many unreadable records multiplied past the lookup's
        deadline: every chunk asks the server for its first plan only."""
        p = _arango([])
        p.execute_query = AsyncMock(side_effect=[
            [{"id": "t1", "hits": [], "window_size": 100, "capped": False}],
            [{"id": "t1", "hits": [], "window_size": 30, "capped": False}],
        ])
        await p.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **{**KWARGS, "window": 400})
        assert [c.kwargs["options"] for c in p.execute_query.await_args_list] == [{"maxNumberOfPlans": 1}] * 2

    async def test_execute_query_hands_its_options_to_the_cursor(self) -> None:
        p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
        p.http_client = AsyncMock()
        p.http_client.execute_aql = AsyncMock(return_value=[])
        await p.execute_query("RETURN 1", {}, timeout_seconds=2.0, options={"maxNumberOfPlans": 1})
        assert p.http_client.execute_aql.await_args.kwargs == {"txn_id": None, "max_runtime": 2.0, "options": {"maxNumberOfPlans": 1}}
        await p.execute_query("RETURN 1", {})
        assert p.http_client.execute_aql.await_args.kwargs == {"txn_id": None}

    async def test_short_chunk_ends_the_walk_with_the_true_window_size(self) -> None:
        p = _arango([])
        p.execute_query = AsyncMock(side_effect=[
            [{"id": "t1", "hits": [], "window_size": 100, "capped": False}],
            [{"id": "t1", "hits": [], "window_size": 30, "capped": False}],
        ])
        rows = (await p.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **{**KWARGS, "window": 400}))[("topic", "t1")]
        assert (rows.window_size, rows.examined) == (130, 130)
        assert p.execute_query.await_count == 2

    async def test_a_walk_past_its_deadline_raises_before_the_next_chunk(self) -> None:
        """Each chunk got at least 0.1 s, so a walk of many chunks could
        overrun the caller's deadline by that much per chunk; and partial
        rows would misstate how much of the window was examined."""
        from unittest.mock import patch

        p = _arango([])
        clock = {"now": 100.0}

        async def slow_chunk(*args: object, **kwargs: object) -> list:
            clock["now"] += 2.0  # each chunk takes 2 s against a 3 s budget
            return [{"id": "t1", "hits": [], "window_size": 100, "capped": False}]

        p.execute_query = AsyncMock(side_effect=slow_chunk)
        with patch("app.services.graph_db.arango.arango_http_provider.time.monotonic", side_effect=lambda: clock["now"]), \
                pytest.raises(TimeoutError):
            await p.get_permitted_entity_records(
                [TOPIC_REF], "org1", "ukey", timeout_seconds=3.0, **{**KWARGS, "window": 2000},
            )
        assert p.execute_query.await_count == 2

    async def test_a_delete_between_by_key_chunks_skips_no_candidate(self) -> None:
        """A by-key window goes on after the last candidate id of the chunk before, never at an offset: person P has
        c001..c300 with only c101 readable, and c050 is deleted after the first chunk. An offset of 100 would start
        the second chunk at c102 and answer that P has no readable record, which is true neither before nor after
        the delete."""
        keys = [f"c{i:03d}" for i in range(1, 301)]

        async def store(query: str, *, bind_vars: dict, **_: object) -> list:
            ref = bind_vars["refs"][0]
            after = ref.get("after")
            win = [k for k in keys if after is None or k > after][bind_vars["offset"]:][:bind_vars["window"]]
            if store.calls == 0:
                keys.remove("c050")  # another writer, between the two chunk queries
            store.calls += 1
            hits = [{"pos": i, "row": {"_key": k}} for i, k in enumerate(win) if k == "c101"]
            return [{"id": ref["id"], "hits": hits, "window_size": len(win), "capped": False,
                     "last": win[-1] if win else None}]

        store.calls = 0
        p = _arango([])
        p.execute_query = AsyncMock(side_effect=store)
        person = {"id": "p1", "type": "person", "connectorIds": ["c1"], "userIds": ["p1"]}
        out = await p.get_permitted_entity_records(
            [person], "org1", "ukey", app_level_connector_ids=["kb"], limit_per_entity=1, offset=0, window=300,
            by_key=True,
        )
        assert [r["_key"] for r in out[("person", "p1")]] == ["c101"]
        binds = [c.kwargs["bind_vars"] for c in p.execute_query.await_args_list]
        assert [b["offset"] for b in binds] == [0, 0]
        assert [b["refs"][0].get("after") for b in binds] == [None, "c100"]

    async def test_a_full_by_key_chunk_without_its_last_id_fails(self) -> None:
        p = _arango([{"id": "p1", "hits": [], "window_size": 100, "capped": False}])
        person = {"id": "p1", "type": "person", "connectorIds": ["c1"], "userIds": ["p1"]}
        with pytest.raises(RuntimeError):
            await p.get_permitted_entity_records(
                [person], "org1", "ukey", app_level_connector_ids=["kb"], limit_per_entity=1, offset=0,
                window=300, by_key=True,
            )

    async def test_record_refs_send_no_window_binds(self) -> None:
        p = _arango([])
        await p.get_permitted_entity_records([RECORD_REF], "org1", "ukey", **KWARGS)
        binds = p.execute_query.await_args.kwargs["bind_vars"]
        assert "window" not in binds and "scan_cap" not in binds


@pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
class TestBoth:
    async def test_hits_come_back_in_window_order_with_the_next_offset(self, make) -> None:
        hits = [{"pos": 7, "row": {"_key": "b"}}, {"pos": 2, "row": {"_key": "a"}}]
        p = make([{"id": "t1", "hits": hits, "window_size": 180, "capped": True}])
        out = await p.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **KWARGS)
        rows = out[("topic", "t1")]
        assert isinstance(rows, PermittedEntityRows)
        assert [r["_key"] for r in rows] == ["a", "b"]
        assert (rows.examined, rows.window_size, rows.capped) == (8, 180, True)

    async def test_fewer_hits_than_the_limit_walked_the_whole_window(self, make) -> None:
        p = make([{"id": "t1", "hits": [{"pos": 0, "row": {"_key": "a"}}], "window_size": 50, "capped": False}])
        out = await p.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **KWARGS)
        assert out[("topic", "t1")].examined == 50

    async def test_missing_inputs_make_no_query(self, make) -> None:
        p = make([])
        assert await p.get_permitted_entity_records([], "org1", "ukey", **KWARGS) == {}
        assert await p.get_permitted_entity_records([TOPIC_REF], "", "ukey", **KWARGS) == {}
        assert await p.get_permitted_entity_records([TOPIC_REF], "org1", "", **KWARGS) == {}
        _call(p).assert_not_awaited()

    async def test_unanswered_ref_is_an_empty_window(self, make) -> None:
        p = make([])
        out = await p.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **KWARGS)
        assert out[("topic", "t1")] == [] and out[("topic", "t1")].window_size == 0

    async def test_failure_raises(self, make) -> None:
        with pytest.raises(RuntimeError):
            await make(RuntimeError("down")).get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **KWARGS)


class TestPermittedEntityRows:
    def test_limit_reached_examines_up_to_the_last_hit(self) -> None:
        rows = PermittedEntityRows.from_window(
            [{"pos": 3, "row": {"_key": "a"}}, {"pos": 9, "row": {"_key": "b"}}],
            limit=2, window_size=100, capped=False,
        )
        assert rows.examined == 10

    def test_extra_hits_past_the_limit_are_dropped(self) -> None:
        rows = PermittedEntityRows.from_window(
            [{"pos": i, "row": {"_key": str(i)}} for i in range(5)], limit=2, window_size=100, capped=False,
        )
        assert [r["_key"] for r in rows] == ["0", "1"] and rows.examined == 2

    def test_a_zero_limit_returns_nothing_and_examines_nothing(self) -> None:
        rows = PermittedEntityRows.from_window(
            [{"pos": 0, "row": {"_key": "a"}}], limit=0, window_size=100, capped=False,
        )
        assert list(rows) == [] and rows.examined == 0 and rows.window_size == 100


class TestAnyoneSharesGrantNothing:
    """As in every access check since #3691: an entity is not reached through
    a record shared with "anyone", which neither backend's walk reads."""

    async def test_neither_walk_reads_anyone_shares(self) -> None:
        neo4j, arango = _neo4j([]), _arango([])
        await neo4j.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **KWARGS)
        await arango.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **KWARGS)
        assert "(a:Anyone)" not in neo4j.client.execute_query.call_args.args[0]
        assert all("FOR a IN anyone" not in c.args[0] for c in arango.execute_query.await_args_list)


class TestNeo4jRoleTestOnlyWhereItCanDropARow:
    """The role walk is ~80% of the statement and nearly all of its planning
    time (~0.6-0.9s cold against ~5ms to run). Candidates are already limited
    to their ref's connectors, so when all of those are app-level the walk
    cannot drop a row and is left out of the statement."""

    APP_LEVEL = {**KWARGS, "app_level_connector_ids": ["kb", "c1"]}

    async def test_all_connectors_app_level_sends_no_role_walk(self) -> None:
        p = _neo4j([])
        await p.get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **self.APP_LEVEL)
        query = p.client.execute_query.call_args.args[0]
        assert "permission_role" not in query
        assert "$app_level_connector_ids" not in query
        # Still pages the same window, still needs the user to exist, still stops at the limit.
        assert "MATCH (u:User {id: $user_key})" in query
        assert query.index("SKIP $offset LIMIT $window") < query.index("UNWIND range(0, size(win) - 1) AS pos")
        assert query.index("UNWIND range(0, size(win) - 1) AS pos") < query.index("LIMIT $limit")

    async def test_one_connector_outside_app_level_keeps_the_role_walk(self) -> None:
        p = _neo4j([])
        mixed = {**TOPIC_REF, "connectorIds": ["c1", "c2"]}
        await p.get_permitted_entity_records([mixed], "org1", "ukey", **self.APP_LEVEL)
        assert "permission_role IS NOT NULL" in p.client.execute_query.call_args.args[0]

    async def test_one_ref_outside_app_level_keeps_the_role_walk_for_its_type(self) -> None:
        p = _neo4j([])
        other = {"id": "t2", "type": "topic", "connectorIds": ["c9"]}
        await p.get_permitted_entity_records([TOPIC_REF, other], "org1", "ukey", **self.APP_LEVEL)
        assert "permission_role IS NOT NULL" in p.client.execute_query.call_args.args[0]

    async def test_decided_per_entity_type(self) -> None:
        p = _neo4j([])
        private_record = {**RECORD_REF, "connectorIds": ["c9"]}
        await p.get_permitted_entity_records([TOPIC_REF, private_record], "org1", "ukey", **self.APP_LEVEL)
        by_type = {
            "record" if "WHERE $offset = 0 AND" in c.args[0] else "topic": c.args[0]
            for c in p.client.execute_query.await_args_list
        }
        assert "permission_role" not in by_type["topic"]
        assert "permission_role IS NOT NULL" in by_type["record"]

    async def test_the_omitted_walk_returns_what_the_full_walk_returns(self) -> None:
        """Same rows, positions and paging for the same server answer: the
        result handling does not depend on which statement ran."""
        hits = [{"pos": 0, "row": {"_key": "a"}}, {"pos": 1, "row": {"_key": "b"}}]
        answer = [{"id": "t1", "hits": hits, "window_size": 180, "capped": False}]
        slim = await _neo4j(answer).get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **self.APP_LEVEL)
        full = await _neo4j(answer).get_permitted_entity_records([TOPIC_REF], "org1", "ukey", **KWARGS)
        rows_of = lambda out: [(list(r), r.examined, r.window_size, r.capped) for r in out.values()]  # noqa: E731
        assert rows_of(slim) == rows_of(full)


class TestNeo4jEntityTypesRunConcurrently:
    """One statement per entity type; run in turn, a cold plan cache made the
    call cost the sum of their planning times and the search ran out of time."""

    async def test_every_type_is_in_flight_at_once(self) -> None:
        import asyncio

        refs = [TOPIC_REF, RECORD_REF, {"id": "s1", "type": "subcategory", "connectorIds": ["c1"]}]
        started: list[str] = []
        all_started = asyncio.Event()

        async def _query(query: str, **kwargs: object) -> list:
            started.append(query)
            if len(started) == len(refs):
                all_started.set()
            # Sequential execution never gets here for the second statement.
            await asyncio.wait_for(all_started.wait(), timeout=SETTLE_S)
            return []

        p = _neo4j([])
        p.client.execute_query = AsyncMock(side_effect=_query)
        await p.get_permitted_entity_records(refs, "org1", "ukey", **KWARGS)
        assert len(started) == 3

    async def test_each_answer_lands_under_its_own_type(self) -> None:
        """A topic and a record may share an id; concurrent answers must not cross."""
        shared_topic = {"id": "x", "type": "topic", "connectorIds": ["c1"]}
        shared_record = {"id": "x", "type": "record", "connectorIds": ["c1"]}

        async def _query(query: str, **kwargs: object) -> list:
            key = "rec" if "WHERE $offset = 0 AND" in query else "top"
            return [{"id": "x", "hits": [{"pos": 0, "row": {"_key": key}}], "window_size": 1, "capped": False}]

        p = _neo4j([])
        p.client.execute_query = AsyncMock(side_effect=_query)
        out = await p.get_permitted_entity_records([shared_topic, shared_record], "org1", "ukey", **KWARGS)
        assert [r["_key"] for r in out[("topic", "x")]] == ["top"]
        assert [r["_key"] for r in out[("record", "x")]] == ["rec"]

    async def test_one_failed_type_fails_the_call(self) -> None:
        """A partial answer would read as "no readable records" for the failed type."""
        async def _query(query: str, **kwargs: object) -> list:
            if "WHERE $offset = 0 AND" in query:
                raise RuntimeError("down")
            return []

        p = _neo4j([])
        p.client.execute_query = AsyncMock(side_effect=_query)
        with pytest.raises(RuntimeError):
            await p.get_permitted_entity_records([TOPIC_REF, RECORD_REF], "org1", "ukey", **KWARGS)


PERSON_REF = {"id": "users:u1", "type": "person", "connectorIds": ["c1"], "userIds": ["u1"], "personIds": [],
              "outTypes": ["AUTHORED_BY"], "inTypes": []}


async def test_listed_records_only_in_a_person_existence_window() -> None:
    """``listed`` (the Knowledge listing's records, indexed or not) is read for person refs in an any-order or by-key
    window only: anywhere else it raises before any query."""
    from app.services.graph_db.common.utils import check_window_mode

    check_window_mode([PERSON_REF], offset=0, any_order=True, by_key=False, listed=True)
    check_window_mode([PERSON_REF], offset=0, any_order=False, by_key=True, listed=True)
    with pytest.raises(ValueError):
        check_window_mode([PERSON_REF], offset=0, any_order=False, by_key=False, listed=True)
    with pytest.raises(ValueError):
        check_window_mode([TOPIC_REF], offset=0, any_order=True, by_key=False, listed=True)
    for provider in (_neo4j([]), _arango([])):
        with pytest.raises(ValueError):
            await provider.get_permitted_entity_records([TOPIC_REF], "org", "u", app_level_connector_ids=[],
                                                        any_order=True, listed=True)


async def test_listed_window_reads_no_indexing_gate_and_skips_placeholders() -> None:
    """The listed window's query keeps the listing's rule (no placeholder, no internal record) in place of the
    indexing gate; Arango is then given no ``completed`` bind, which it would reject as unused."""
    neo = _neo4j([])
    await neo.get_permitted_entity_records([PERSON_REF], "org", "u", app_level_connector_ids=[], window=5,
                                           any_order=True, listed=True)
    cypher = neo.client.execute_query.await_args.args[0]
    assert "isPlaceholder" in cypher and "isInternal" in cypher and "$completed" not in cypher
    arango = _arango([])
    await arango.get_permitted_entity_records([PERSON_REF], "org", "u", app_level_connector_ids=[], window=5,
                                              by_key=True, listed=True)
    call = arango.execute_query.await_args
    aql, binds = call.args[0], call.kwargs["bind_vars"]
    assert "isPlaceholder" in aql and "isInternal" in aql and "@completed" not in aql and "completed" not in binds
