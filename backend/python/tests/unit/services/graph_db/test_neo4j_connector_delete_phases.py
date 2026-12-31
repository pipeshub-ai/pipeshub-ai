"""A connector delete commits per batch: one explicit transaction would hit the server timeout."""
from __future__ import annotations

import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest
from neo4j.exceptions import Neo4jError

from app.services.graph_db.common.cascade_retry import CASCADE_ATTEMPTS
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider() -> Neo4jProvider:
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = MagicMock()
    p.client = MagicMock(execute_query=AsyncMock(return_value=[]))
    # Every other coroutine the delete may call (cleanup steps added later) is a mock too.
    for name, _ in inspect.getmembers(Neo4jProvider, inspect.iscoroutinefunction):
        if name not in (
            "_delete_connector_instance", "_sweep_writes_during_delete", "sweep_deleted_connector_writes",
        ):
            setattr(p, name, AsyncMock())
    p.get_document = AsyncMock(return_value={"type": "Jira"})
    p.collect_connector_entities = AsyncMock(return_value={
        "record_keys": [], "record_group_keys": [], "role_keys": [], "group_keys": [],
        "virtual_record_ids": [],
    })
    p._get_all_edge_collections = AsyncMock(return_value=[])
    p._collect_isoftype_targets = AsyncMock(return_value=([], True))
    p.delete_blocks_by_connector_id = AsyncMock(return_value=0)
    p.begin_transaction = AsyncMock(return_value="txn")
    p.commit_transaction = AsyncMock()
    p.rollback_transaction = AsyncMock()
    p._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
    p._collect_connector_taxonomy_targets = AsyncMock(return_value=([], True))
    p._delete_type_docs_matching_record_keys = AsyncMock(return_value=0)
    p._sweep_orphan_type_docs_for_org = AsyncMock(return_value=0)
    p.delete_unlinked_taxonomy_nodes = AsyncMock(return_value=0)
    p._delete_nodes_by_keys.side_effect = lambda *a, **k: (1, 0)
    p._delete_nodes_by_connector_id = AsyncMock(return_value=(0, True))
    p._delete_stage_states_by_connector_id = AsyncMock(return_value=(0, True))
    p._count_connector_blocks_and_stage_states = AsyncMock(return_value=0)
    p.remove_authenticated_as = AsyncMock()
    p._stash_connector_delete_handles = AsyncMock(side_effect=lambda _c, groups, vrids: (list(groups), vrids))
    p._delete_connector_with_its_delete_handles = AsyncMock(return_value=1)
    return p


@pytest.mark.asyncio
async def test_connector_delete_does_not_open_an_explicit_transaction() -> None:
    p = _provider()
    result = await p._delete_connector_instance("c1", "org")

    assert result["success"] is True, result
    assert p.begin_transaction.await_args.kwargs["explicit"] is False


@pytest.mark.asyncio
async def test_failed_batch_keeps_the_app_node() -> None:
    p = _provider()
    p.collect_connector_entities.return_value["role_keys"] = ["r1"]
    p._delete_nodes_by_keys.side_effect = lambda _tx, keys, coll, **_: (0, 1) if keys == ["r1"] else (1, 0)

    result = await p._delete_connector_instance("c1", "org")

    assert result["success"] is False, result
    assert all(c.args[1] != ["c1"] for c in p._delete_nodes_by_keys.await_args_list)
    p._delete_connector_with_its_delete_handles.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_retry_reports_the_ids_an_earlier_attempt_already_deleted() -> None:
    """An attempt that failed after its record-group batches committed leaves fewer groups to
    collect; the stash still holds them, so the vector cleanup strips every one."""
    p = _provider()
    p.collect_connector_entities.return_value.update(record_group_keys=["g2"], virtual_record_ids=["v2"])
    p._stash_connector_delete_handles.side_effect = None
    p._stash_connector_delete_handles.return_value = (["g1", "g2"], ["v1", "v2"])

    result = await p._delete_connector_instance("c1", "org")

    assert result["success"] is True, result
    assert result["record_group_ids"] == ["g1", "g2"]
    # Without membership cleanup the explicit list is the only way to reach the points.
    assert result["virtual_record_ids"] == ["v1", "v2"]
    p._stash_connector_delete_handles.assert_awaited_once_with("c1", ["g2"], ["v2"])
    p._delete_connector_with_its_delete_handles.assert_awaited_once_with("c1")


@pytest.mark.asyncio
async def test_nothing_is_deleted_when_the_ids_cannot_be_stashed() -> None:
    p = _provider()
    p._stash_connector_delete_handles.side_effect = ConnectionError("graph down")

    result = await p._delete_connector_instance("c1", "org")

    assert result["success"] is False, result
    p.delete_blocks_by_connector_id.assert_not_awaited()
    p._delete_nodes_by_keys.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_caller_transaction_deletes_without_a_stash() -> None:
    """One transaction commits or rolls back whole: nothing is left for a retry to miss."""
    p = _provider()

    result = await p._delete_connector_instance("c1", "org", transaction="caller-txn")

    assert result["success"] is True, result
    p._stash_connector_delete_handles.assert_not_awaited()
    p._delete_connector_with_its_delete_handles.assert_not_awaited()
    assert any(c.args[1] == ["c1"] for c in p._delete_nodes_by_keys.await_args_list)


class TestStash:
    @staticmethod
    def _stash_provider(existing: list[dict]) -> Neo4jProvider:
        p = Neo4jProvider.__new__(Neo4jProvider)
        p.logger = MagicMock()
        p.client = MagicMock(execute_query=AsyncMock(side_effect=lambda q, **_: existing if "RETURN" in q else []))
        return p

    @pytest.mark.asyncio
    async def test_only_new_ids_are_written_and_all_are_returned(self) -> None:
        p = self._stash_provider([{"kind": "recordGroup", "ids": ["g1"]}, {"kind": "virtualRecord", "ids": ["v1"]}])

        groups, vrids = await p._stash_connector_delete_handles("c1", ["g1", "g2", "g2", ""], ["v2"])

        assert (groups, vrids) == (["g1", "g2"], ["v1", "v2"])
        writes = [c.kwargs["parameters"] for c in p.client.execute_query.await_args_list[1:]]
        assert writes == [
            {"connector_id": "c1", "kind": "recordGroup", "ids": ["g2"]},
            {"connector_id": "c1", "kind": "virtualRecord", "ids": ["v2"]},
        ]

    @pytest.mark.asyncio
    async def test_ids_are_written_in_chunks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.services.graph_db.neo4j.neo4j_provider as module

        monkeypatch.setattr(module, "_CONNECTOR_DELETE_HANDLE_CHUNK", 2)
        p = self._stash_provider([])

        groups, vrids = await p._stash_connector_delete_handles("c1", ["a", "b", "c"], None)

        assert (groups, vrids) == (["a", "b", "c"], None)
        assert [c.kwargs["parameters"]["ids"] for c in p.client.execute_query.await_args_list[1:]] == [["a", "b"], ["c"]]

    @pytest.mark.asyncio
    async def test_a_failed_write_raises(self) -> None:
        p = self._stash_provider([])
        p.client.execute_query.side_effect = [[], ConnectionError("graph down")]
        with pytest.raises(ConnectionError):
            await p._stash_connector_delete_handles("c1", ["g1"], None)


# ---- a delete that races a push, or a second deleter ---------------------------------



def _deadlock() -> Neo4jError:
    return Neo4jError._hydrate_neo4j(code="Neo.TransientError.Transaction.DeadlockDetected", message="deadlock")


def _real_rule(p: Neo4jProvider) -> None:
    p._assert_none_remain = Neo4jProvider._assert_none_remain.__get__(p)


@pytest.mark.asyncio
async def test_a_second_deleter_that_found_the_nodes_gone_succeeds() -> None:
    """A rival (the finisher, an owner's retry) removed every node first: nothing remains, so this delete is done."""
    p = _provider()
    _real_rule(p)
    p.collect_connector_entities.return_value.update(record_keys=["r1"], record_group_keys=["g1"])
    p._delete_nodes_by_keys.side_effect = lambda *a, **k: (0, 0)
    p.get_existing_keys = AsyncMock(return_value=set())

    result = await p._delete_connector_instance("c1", "org")

    assert result["success"] is True, result
    checked = {c.args[0] for c in p.get_existing_keys.await_args_list}
    assert {"records", "recordGroups", "apps"} <= checked


@pytest.mark.asyncio
async def test_a_node_that_remains_fails_the_delete_and_keeps_the_app() -> None:
    p = _provider()
    _real_rule(p)
    p.collect_connector_entities.return_value.update(record_keys=["r1", "r2"])
    p._delete_nodes_by_keys.side_effect = lambda *a, **k: (1, 0)
    p.get_existing_keys = AsyncMock(side_effect=lambda coll, keys, tx=None: {"r2"} if coll == "records" else set())

    result = await p._delete_connector_instance("c1", "org")

    assert result["success"] is False and "remain" in result["error"]
    p._delete_connector_with_its_delete_handles.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_type_docs_are_measured_per_collection() -> None:
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = MagicMock()
    p.client = MagicMock()
    p._delete_nodes_by_keys = AsyncMock(return_value=(0, 0))
    p.get_existing_keys = AsyncMock(return_value=set())
    targets = [{"collection": "files", "key": "f1"}, {"collection": "mails", "key": "m1"}]

    total, _ = await p._delete_isoftype_targets_from_collected("t", targets)

    assert total == 0
    assert [c.args[0] for c in p.get_existing_keys.await_args_list] == ["files", "mails"]
    p.get_existing_keys = AsyncMock(side_effect=lambda coll, keys, tx=None: {"m1"} if coll == "mails" else set())
    with pytest.raises(Exception, match="mails"):
        await p._delete_isoftype_targets_from_collected("t", targets)


@pytest.mark.asyncio
async def test_the_type_nodes_a_connector_delete_collects_are_named_by_their_collection() -> None:
    """Every record type's node is found, and named by the collection the delete addresses, not by its label."""
    from app.config.constants.arangodb import RECORD_TYPE_COLLECTION_MAPPING
    from app.config.constants.neo4j import collection_to_label

    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = MagicMock()
    rows = [
        {"target": {"label": collection_to_label(c), "key": f"k-{c}", "full_id": f"k-{c}"}}
        for c in sorted(set(RECORD_TYPE_COLLECTION_MAPPING.values()))
    ]
    p.client = MagicMock(execute_query=AsyncMock(return_value=rows))

    targets, ok = await p._collect_isoftype_targets(None, "c1")

    assert ok is True
    assert sorted(t["collection"] for t in targets) == sorted(set(RECORD_TYPE_COLLECTION_MAPPING.values()))
    assert all(t["key"] == f"k-{t['collection']}" for t in targets)
    asked = p.client.execute_query.await_args.kwargs["parameters"]["type_labels"]
    assert set(asked) == {collection_to_label(c) for c in RECORD_TYPE_COLLECTION_MAPPING.values()}


@pytest.mark.asyncio
async def test_the_orphan_sweep_filters_code_files_on_both_properties_of_their_org_index() -> None:
    """The (orgId, id) index serves only a query on both; the other type labels have no such index and keep the org filter alone."""
    from app.config.constants.arangodb import CollectionNames
    from app.config.constants.neo4j import collection_to_label

    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = MagicMock()
    p.client = MagicMock(execute_query=AsyncMock(return_value=[]))

    assert await p._sweep_orphan_type_docs_for_org("org") == 0

    by_org = [c for c in p.client.execute_query.await_args_list if "{orgId: $org_id}" in c.args[0]]
    assert len(by_org) == len(p._record_type_labels())
    assert all(c.kwargs["parameters"] == {"org_id": "org"} for c in by_org)
    assert all("NOT EXISTS { MATCH (:Record {id: t.id}) }" in c.args[0] for c in by_org)
    assert all("AND NOT EXISTS { MATCH (:Record)-[:IS_OF_TYPE]->(t) }" in c.args[0] for c in by_org)
    code_file = collection_to_label(CollectionNames.CODE_FILES.value)
    assert [c.args[0].split("`")[1] for c in by_org if "WHERE t.id > '' AND NOT EXISTS" in c.args[0]] == [code_file]
    assert any("ON (n.orgId, n.id)" in q and f"(n:{code_file})" in q for q in p._generate_performance_indexes())


def _batch_provider(errors: list[BaseException]) -> tuple[Neo4jProvider, AsyncMock]:
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = MagicMock()
    outcomes = [*errors, [{"deleted_count": 2}]]
    execute = AsyncMock(side_effect=outcomes)
    p.client = MagicMock(execute_query=execute)
    return p, execute


@pytest.mark.asyncio
async def test_a_batch_that_deadlocked_with_a_push_runs_again() -> None:
    p, execute = _batch_provider([_deadlock()])
    stats: dict[str, int] = {}

    deleted, failed = await p._delete_nodes_by_keys(None, ["a", "b"], "records", retry_conflicts=True, stats=stats)

    assert (deleted, failed) == (2, 0)
    assert execute.await_count == 2 and stats == {"retries": 1}


@pytest.mark.asyncio
async def test_without_the_retry_the_deadlock_fails_the_batch() -> None:
    """Negative control for the cascade retry: the round-3 code left the KB DELETING with its record."""
    p, execute = _batch_provider([_deadlock()])

    deleted, failed = await p._delete_nodes_by_keys(None, ["a", "b"], "records")

    assert (deleted, failed) == (0, 1) and execute.await_count == 1


@pytest.mark.asyncio
async def test_the_batch_retry_is_bounded_and_ignores_other_errors() -> None:
    from app.services.graph_db.common.cascade_retry import CASCADE_ATTEMPTS

    p, execute = _batch_provider([_deadlock() for _ in range(CASCADE_ATTEMPTS)])
    assert await p._delete_nodes_by_keys(None, ["a"], "records", retry_conflicts=True) == (0, 1)
    assert execute.await_count == CASCADE_ATTEMPTS

    p, execute = _batch_provider([RuntimeError("syntax")])
    assert await p._delete_nodes_by_keys(None, ["a"], "records", retry_conflicts=True) == (0, 1)
    assert execute.await_count == 1


MEMORY_CODES = [
    "Neo.TransientError.General.MemoryPoolOutOfMemoryError",
    "Neo.TransientError.General.TransactionMemoryLimit",
    "Neo.TransientError.General.TransactionOutOfMemoryError",
]


def _memory_bound_provider(
    fits: int, code: str = MEMORY_CODES[0], heavy: str | None = None, links: float = 0,
) -> tuple[Neo4jProvider, list[int], set[str]]:
    """A server that refuses a delete of more than ``fits`` nodes, or of any that includes ``heavy`` while it has ``links``."""
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = MagicMock()
    sizes: list[int] = []
    gone: set[str] = set()

    async def execute(_query: str, *, parameters: dict, txn_id: str | None = None) -> list[dict]:
        nonlocal links
        keys = parameters["keys"]
        if "links" in parameters:
            assert keys == [heavy], "only a node that does not fit alone loses its links first"
            cut = min(links, parameters["links"])
            links -= cut
            return [{"deleted": cut}]
        sizes.append(len(keys))
        if len(keys) > fits or (heavy in keys and links):
            raise Neo4jError._hydrate_neo4j(code=code, message="memory limit reached")
        gone.update(keys)
        return [{"deleted_count": len(keys)}]

    p.client = MagicMock(execute_query=execute)
    return p, sizes, gone


@pytest.mark.asyncio
async def test_a_large_connectors_records_go_in_batches_the_server_has_memory_for() -> None:
    p, sizes, gone = _memory_bound_provider(fits=500)
    keys = [f"r{i}" for i in range(1200)]

    assert await p._delete_nodes_by_keys("txn", keys, "records", retry_conflicts=True) == (1200, 0)
    assert sizes == [500, 500, 200] and gone == set(keys)
    p.logger.error.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", MEMORY_CODES)
async def test_a_batch_refused_for_memory_is_split_until_it_fits(code: str) -> None:
    p, sizes, gone = _memory_bound_provider(fits=3, code=code)
    keys = [f"r{i}" for i in range(10)]

    assert await p._delete_nodes_by_keys("txn", keys, "records", retry_conflicts=True) == (10, 0)
    assert sizes == [10, 5, 2, 3, 5, 2, 3] and gone == set(keys)
    p.logger.error.assert_not_called()


@pytest.mark.asyncio
async def test_a_single_node_refused_for_memory_loses_its_links_first() -> None:
    """A group with 60,000 members: no batch size makes its delete fit. Before, every attempt ended at that node."""
    p, sizes, gone = _memory_bound_provider(fits=4, heavy="r0", links=60_000)
    keys = [f"r{i}" for i in range(8)]

    assert await p._delete_nodes_by_keys("txn", keys, "groups", 4, retry_conflicts=True) == (8, 0)
    assert sizes == [4, 2, 1, 1, 1, 2, 4] and gone == set(keys)
    p.logger.error.assert_not_called()


@pytest.mark.asyncio
async def test_a_single_node_still_refused_is_the_only_one_of_its_batch_that_stays(no_wait) -> None:
    p, sizes, gone = _memory_bound_provider(fits=4, heavy="r0", links=float("inf"))
    p._unlink = AsyncMock()
    keys = [f"r{i}" for i in range(8)]

    assert await p._delete_nodes_by_keys("txn", keys, "records", 4, retry_conflicts=True) == (7, 1)
    p._unlink.assert_awaited_once()
    assert sizes == [4, 2, *[1] * (CASCADE_ATTEMPTS + 1), 1, 2, 4] and gone == set(keys) - {"r0"}


@pytest.mark.asyncio
@pytest.mark.parametrize("links_refused", [False, True], ids=["the nodes are refused", "their links are refused too"])
async def test_a_server_with_no_memory_left_is_waited_for_once_and_not_asked_for_every_node(no_wait, links_refused: bool) -> None:
    p, sizes, gone = _memory_bound_provider(fits=0)
    p._unlink = AsyncMock(side_effect=Neo4jError._hydrate_neo4j(code=MEMORY_CODES[0], message="limit") if links_refused else None)
    keys = [f"r{i}" for i in range(500)]

    assert await p._delete_nodes_by_keys("txn", keys, "records", retry_conflicts=True) == (0, 1)
    assert no_wait.await_count == CASCADE_ATTEMPTS - 1 and len(sizes) < 50 and not gone
    assert 10 <= p._unlink.await_count < 10 + CASCADE_ATTEMPTS


@pytest.mark.asyncio
async def test_a_refusal_inside_a_callers_transaction_is_not_split() -> None:
    """The refusal ended the transaction: only its owner can run it again."""
    p, sizes, _ = _memory_bound_provider(fits=1)

    assert await p._delete_nodes_by_keys("txn", ["a", "b"], "records") == (0, 1)
    assert sizes == [2]


@pytest.mark.asyncio
async def test_the_type_nodes_named_like_a_record_are_deleted_in_batches() -> None:
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.client = MagicMock(execute_query=AsyncMock(side_effect=lambda _q, parameters, **_: [{"rid": k} for k in parameters["keys"]]))
    p._record_type_labels = MagicMock(return_value=["File", "Mail"])

    assert await p._delete_type_docs_matching_record_keys("txn", ["a", "b", "c"], batch_size=2) == 6
    sent = [c.kwargs["parameters"]["keys"] for c in p.client.execute_query.await_args_list]
    assert sent == [["a", "b"], ["c"], ["a", "b"], ["c"]]


@pytest.mark.asyncio
async def test_get_existing_keys_reads_the_collection_and_raises_on_a_failed_read() -> None:
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = MagicMock()
    p.client = MagicMock(execute_query=AsyncMock(return_value=[{"id": "a"}]))
    assert await p.get_existing_keys("records", ["a", "b", "a", ""]) == {"a"}
    assert p.client.execute_query.await_args.kwargs["parameters"] == {"keys": ["a", "b"]}
    p.client.execute_query.side_effect = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await p.get_existing_keys("records", ["a"])
    assert await p.get_existing_keys("records", []) == set()



@pytest.fixture
def no_wait(monkeypatch) -> AsyncMock:
    wait = AsyncMock()
    monkeypatch.setattr("app.services.graph_db.neo4j.neo4j_provider.cascade_backoff", wait)
    return wait


@pytest.mark.asyncio
async def test_blocks_and_stage_states_written_during_the_delete_are_swept_until_none_is_left(no_wait) -> None:
    """A duplicate code file indexed while the delete runs projects its blocks after the blocks
    step; a stage job can record a state. The delete has committed and nothing runs it again,
    so the sweep repeats until the connector has none left."""
    p = _provider()
    p.delete_blocks_by_connector_id = AsyncMock(side_effect=[0, 6, 0])
    p._delete_stage_states_by_connector_id = AsyncMock(side_effect=[(0, True), (0, False), (1, True)])
    p._count_connector_blocks_and_stage_states = AsyncMock(side_effect=[1, 0])

    result = await p._delete_connector_instance("c1", "org")

    assert result["success"] is True and result["cleanupPending"] is False, result
    assert [c.args for c in p.delete_blocks_by_connector_id.await_args_list] == [("c1",)] * 3
    assert p._delete_stage_states_by_connector_id.await_args_list[-1].args == (None, "c1")
    assert no_wait.await_args.kwargs["base"] >= 0.5
    p.logger.error.assert_not_called()


@pytest.mark.asyncio
async def test_what_outlasts_every_sweep_is_reported_pending_for_the_late_write_sweep(no_wait) -> None:
    p = _provider()
    p._count_connector_blocks_and_stage_states = AsyncMock(return_value=2)

    result = await p._delete_connector_instance("c1", "org")

    assert result["success"] is True and result["cleanupPending"] is True, result
    assert p._count_connector_blocks_and_stage_states.await_count == CASCADE_ATTEMPTS
    assert any(
        "still has 2 block(s) or stage state(s)" in c.args[0] and "late-write sweep" in c.args[0]
        for c in p.logger.warning.call_args_list
    )


@pytest.mark.asyncio
async def test_one_late_write_pass_removes_blocks_and_stage_states_then_counts() -> None:
    p = _provider()
    p.delete_blocks_by_connector_id = AsyncMock(return_value=4)
    p._delete_stage_states_by_connector_id = AsyncMock(return_value=(2, True))
    p._count_connector_blocks_and_stage_states = AsyncMock(return_value=1)

    assert await p.sweep_deleted_connector_writes("c1") == (6, 1)
    p._delete_stage_states_by_connector_id.assert_awaited_once_with(None, "c1")


@pytest.mark.asyncio
async def test_a_block_removal_that_fails_does_not_hold_back_the_stage_states() -> None:
    """Both removals run in every pass; the pass still fails, so the next one retries the blocks."""
    p = _provider()
    p.delete_blocks_by_connector_id = AsyncMock(side_effect=RuntimeError("blocks"))
    p._delete_stage_states_by_connector_id = AsyncMock(return_value=(2, True))
    p._count_connector_blocks_and_stage_states = AsyncMock(return_value=0)

    with pytest.raises(RuntimeError, match="blocks"):
        await p.sweep_deleted_connector_writes("c1")
    p._delete_stage_states_by_connector_id.assert_awaited_once_with(None, "c1")
    p._count_connector_blocks_and_stage_states.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_late_write_pass_raises_what_the_store_raises() -> None:
    """The late-write sweep retries a pass that failed; it must not read as an empty connector."""
    p = _provider()
    p._count_connector_blocks_and_stage_states = AsyncMock(side_effect=RuntimeError("unavailable"))
    with pytest.raises(RuntimeError):
        await p.sweep_deleted_connector_writes("c1")


@pytest.mark.asyncio
async def test_a_connector_delete_backs_off_its_node_batches_like_its_other_steps() -> None:
    """Indexing still writing a deleted connector's records conflicts with its node batches too:
    at the cascade's 50 ms base they lost every attempt before the sweep could run."""
    from app.services.graph_db.common.cascade_retry import CONNECTOR_DELETE_BASE_SECONDS

    p = _provider()
    p._collect_isoftype_targets = AsyncMock(return_value=([{"id": "f1", "collection": "files"}], True))

    result = await p._delete_connector_instance("c1", "org")

    assert result["success"] is True, result
    assert p._delete_isoftype_targets_from_collected.await_args.kwargs["backoff_base"] == CONNECTOR_DELETE_BASE_SECONDS
    batch_calls = p._delete_nodes_by_keys.await_args_list
    assert batch_calls and all(c.kwargs.get("backoff_base") == CONNECTOR_DELETE_BASE_SECONDS for c in batch_calls
                               if c.kwargs.get("retry_conflicts"))


@pytest.mark.asyncio
async def test_a_node_batch_that_loses_to_a_writer_waits_the_base_it_was_given(no_wait) -> None:
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = MagicMock()
    conflict = Neo4jError("deadlock")
    p.is_write_conflict = MagicMock(return_value=True)
    p.client = MagicMock(execute_query=AsyncMock(side_effect=[conflict, [{"deleted_count": 1}]]))

    assert await p._delete_nodes_by_keys("txn", ["a"], "records", retry_conflicts=True, backoff_base=0.5) == (1, 0)
    assert no_wait.await_args.kwargs["base"] == 0.5

    no_wait.reset_mock()
    p.client.execute_query = AsyncMock(side_effect=[conflict, [{"deleted_count": 1}]])
    assert await p._delete_nodes_by_keys("txn", ["a"], "records", retry_conflicts=True) == (1, 0)
    assert "base" not in no_wait.await_args.kwargs
