"""A conditional write that waited for another writer compares with what that writer committed.

Two writers read one state; the first writes and has not committed yet when the second starts. The second waits for the row and must then be
refused: its expectation no longer holds. A condition planned as an anti-join is not read again after such a wait, so each of these methods locks
the row in a statement of its own first. Every case here waits for real (``_commit_once_waited_for``), so none depends on timing."""
from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest

from app.modules.code_graph.build_state import BuildStateStore, sync_point_key_for
from app.services.graph_db.conditions import Cond
from app.services.graph_db.push_claim import PushClaim, PushExpect, PushSet

from .pg_support import new_org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.graph_db.postgres.provider import PostgresGraphProvider


pytestmark = pytest.mark.integration


class Case(NamedTuple):
    collection: str
    stored: dict[str, Any]
    #: what the first writer changes: the second's expectation then no longer holds
    first: dict[str, Any]
    second: Callable[[PostgresGraphProvider, str], Awaitable[Any]]


CASES: dict[str, Case] = {
    "update_sync_point_if": Case("syncPoints", {"syncPointKey": "n1", "rev": 1}, {"rev": 2},
                                 lambda p, _o: p.update_sync_point_if("n1", {"rev": 1}, {"rev": 2, "late": True}, "syncPoints")),
    "update_node_fields_if_match": Case("records", {"rev": 1}, {"rev": 2}, lambda p, _o: p.update_node_fields_if_match("n1", "records", {"late": True}, {"rev": 1})),
    "update_nodes_fields_if_match": Case("records", {"rev": 1}, {"rev": 2}, lambda p, _o: p.update_nodes_fields_if_match("records", [("n1", {"late": True}, {"rev": 1})])),
    "update_node_fields_if": Case("records", {"rev": 1}, {"rev": 2}, lambda p, _o: p.update_node_fields_if("n1", "records", {"late": True}, [Cond("rev", "eq", 1)])),
    "update_nodes_if": Case("records", {"rev": 1}, {"rev": 2}, lambda p, _o: p.update_nodes_if("records", {"n1": {"late": True}}, [Cond("rev", "eq", 1)])),
    "update_node_if_match": Case("agentInstances", {"rev": 1}, {"rev": 2},
                                 lambda p, o: p.update_node_if_match("n1", "agentInstances", {"_key": "n1", "orgId": o, "rev": 2, "late": True}, "rev", 1)),
    "update_node_if_unchanged": Case("records", {"rev": 1}, {"rev": 2}, lambda p, _o: p.update_node_if_unchanged("n1", "records", {"late": True}, {"rev": 1}, {"rev": 1})),
    "delete_node_if_match": Case("agentInstances", {"rev": 1}, {"rev": 2}, lambda p, _o: p.delete_node_if_match("n1", "agentInstances", {"rev": 1})),
    "delete_nodes_if": Case("agentInstances", {"rev": 1}, {"rev": 2}, lambda p, _o: p.delete_nodes_if("agentInstances", ["n1"], conditions=[Cond("rev", "eq", 1)])),
    "compare_and_set_nodes": Case("records", {"rev": 1}, {"rev": 2}, lambda p, _o: p.compare_and_set_nodes("records", "rev", [("n1", {"late": True}, 1)])),
    "compare_and_set_indexing_status": Case("records", {"indexingStatus": "QUEUED"}, {"indexingStatus": "COMPLETED"},
                                            lambda p, _o: p.compare_and_set_indexing_status(["n1"], "QUEUED", "IN_PROGRESS")),
    "compare_and_set_record_fields": Case("records", {"contentRev": "c1"}, {"contentRev": "c2"}, lambda p, _o: p.compare_and_set_record_fields(["n1"], "c1", {"late": True})),
    "stage_state_compare_and_set": Case("stageStates", {"status": "pending", "attempt": 1}, {"status": "running"},
                                        lambda p, _o: p.stage_state_compare_and_set("n1", "pending", "running", {"late": True})),
    "stage_state_followers_cas": Case("stageStates", {"status": "running", "attempt": 1}, {"attempt": 2},
                                      lambda p, _o: p.stage_state_followers_cas("n1", expected_attempt=1, expected_after_key=None, after_key="late", clear_due=False)),
    "claim_push_record": Case("records", {"connectorId": "kb1", "externalRecordId": "d1", "externalRevisionId": "r1", "version": 1}, {"version": 2},
                              lambda p, o: p.claim_push_record(kb_id="kb1", org_id=o, key="n1", expected=PushExpect(document_id="d1", revision="r1", version=1),
                                                               new=PushSet(document_id="late", version=2))),
}


@contextlib.asynccontextmanager
async def _holding(p: PostgresGraphProvider) -> AsyncIterator[tuple[str, int]]:
    """An open transaction and the server process that holds what it writes. A case that fails before its commit rolls it back: left open it keeps its
    connection, and closing the database at the end of the test waits for that one."""
    transaction = await p.begin_transaction([], [])
    try:
        yield transaction, await p.run_in_transaction(transaction, lambda tx: tx.fetchval("SELECT pg_backend_pid()"))
    finally:
        await p.rollback_transaction(transaction)      # nothing left to do after a commit


async def _commit_once_waited_for(p: PostgresGraphProvider, transaction: str, holder: int, second: asyncio.Task) -> Any:  # noqa: ANN401
    """Commits what ``holder`` wrote once ``second`` has asked for the row it keeps; the answer of ``second``. A task that ended instead never met it: the case
    would prove nothing."""
    try:
        async with asyncio.timeout(20):
            while not await p._q(lambda tx: tx.fetchval("SELECT count(*) FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid))", holder), None):
                assert not second.done(), f"the second writer did not wait: {second}"
                await asyncio.sleep(0.01)
        await p.commit_transaction(transaction)
        return await second
    finally:
        second.cancel()
        await asyncio.wait([second])


@pytest.mark.parametrize("name", sorted(CASES))
async def test_a_writer_that_waited_is_refused_when_its_expectation_no_longer_holds(name: str, pg_provider: PostgresGraphProvider, org_ctx) -> None:
    case, p, org = CASES[name], pg_provider, new_org()
    with org_ctx(org):
        await p.batch_upsert_nodes([{"_key": "kb1", "orgId": org, "type": "KB"}], "apps")
        await p.batch_upsert_nodes([{"_key": "n1", "orgId": org, **case.stored}], case.collection)
        async with _holding(p) as (transaction, holder):
            await p.run_in_transaction(transaction, lambda tx: tx.execute(
                "UPDATE graph.nodes SET doc = doc || $4::jsonb WHERE org_id = $1 AND coll = $2 AND id = $3", org, case.collection, "n1", json.dumps(case.first)))
            answer = await _commit_once_waited_for(p, transaction, holder, asyncio.create_task(case.second(p, org)))
        assert not answer or answer is PushClaim.LOST, f"{name} answered {answer!r}: it applied to a row it had not compared"
        left = await p.get_document("n1", case.collection)
        assert left is not None and "late" not in {*left, *map(str, left.values())}, left
        assert {k: left.get(k) for k in case.first} == case.first


async def test_a_build_asked_for_while_the_running_one_is_closed_stays_owed(pg_provider: PostgresGraphProvider, org_ctx) -> None:
    """The last files of a push finish indexing just as the build before them ends. Their request is not in that build, so it must stay owed: a
    request cleared here leaves the repository's code graph without those files until something else asks for a build."""
    p, org, group = pg_provider, new_org(), "repo-1"
    store = BuildStateStore(p)
    with org_ctx(org):
        await store.mark_requested(org, "conn-1", group, 1)
        start = await store.begin(org, "conn-1", group, "lease-1")
        async with _holding(p) as (transaction, holder):
            await p.upsert_sync_point(sync_point_key_for(group), {"edgeBuildPending": True, "edgeBuildRequestedAt": 2, "edgeBuildRequestId": "request-2"},
                                      "syncPoints", transaction=transaction)
            closing = asyncio.create_task(store.settle_built(org, group, lease_token="lease-1", start=start, started_at_ms=1, advance_watermark=True, full=False))
            assert await _commit_once_waited_for(p, transaction, holder, closing) is True
        state = await store.read(org, group)
        assert (state.pending, state.request_id, state.lease_token) == (True, "request-2", None)
