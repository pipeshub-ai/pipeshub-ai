"""ArangoDB's grant lock (``common.grant_locks``): a lock document is replaced by itself; every write of a grant holds its nodes' locks;
and a lock lost at a grant is taken first by the next attempt of the same work, which begins again while another transaction holds it.

On ArangoDB a key held by another stream transaction is refused at once ("timeout waiting to lock key"); and a transaction that began
before the holder committed could still take a lock written as an empty update, which the server does not count as a change. The real-store
behaviour is pinned by ``tests/integration/graph_db/test_grant_writers_one_connector_real_backends.py``, ``test_grant_writers_generated_real_backends.py``
and ``test_arango_stale_grant_writer_real_backend.py``; these pin the statements and the retry without a server.
"""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.graph_db_exceptions import GraphWriteError
from app.services.graph_db.arango import arango_http_provider as module
from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.grant_locks import retried_work, work
from app.services.graph_db.conditions import EQ, Cond
from app.utils import store_deadline as store_deadline_module
from app.utils.store_deadline import store_deadline
from harness_core.testing.clock import ManualClock
from tests.support.log_capture import logged_line

HELD = Exception('Query failed (status=409): {"errorNum":1200,"errorMessage":"AQL: timeout waiting to lock key"}')
OTHER = Exception('Query failed (status=400): {"errorNum":1579,"errorMessage":"access after data-modification"}')
WRITE = ["records", "permission", "apps", "organizations"]


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=logging.getLogger("arango-grant-lock-test"), config_service=MagicMock())
    p.http_client = MagicMock()
    p.http_client.begin_transaction = AsyncMock(side_effect=[f"t{n}" for n in range(1, 100)])
    p.http_client.abort_transaction = AsyncMock()
    p.http_client.commit_transaction = AsyncMock()
    p.http_client.execute_aql = AsyncMock(return_value=[1])
    monkeypatch.setattr(p, "_with_added", AsyncMock(side_effect=lambda r, w: (r, w)))
    monkeypatch.setattr(p, "_ensure_deletion_log", AsyncMock(), raising=False)
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    token = module._LOCKS_LOST.set(None)
    yield p
    module._LOCKS_LOST.reset(token)


def test_a_lock_document_is_replaced_by_itself_never_updated_with_nothing() -> None:
    head, _ = ArangoHTTPProvider._app_lock_aql([("users", "u", "records", "r"), ("users", "u", "teams", "t")])
    assert "WITH {}" not in head
    for coll in ("organizations", "apps"):
        assert f'REPLACE d WITH UNSET(d, "_id", "_key", "_rev") IN {coll} OPTIONS {{ skipDocumentValidation: true }}' in head


def test_every_node_a_grant_goes_into_is_locked_and_one_that_names_no_org_locks_the_bound_org() -> None:
    _, binds = ArangoHTTPProvider._app_lock_aql([("organizations", "o", "records", "r"), ("users", "u", "apps", "kb"), ("users", "u", "agentInstances", "a")])
    assert binds["lock_targets"] == [{"c": "agentInstances", "k": "a", "i": False}, {"c": "apps", "k": "kb", "i": False},
                                     {"c": "records", "k": "r", "i": False}]
    assert "(t == null OR unnamed ? @lock_org : t.orgId)" in module._LOCK_NODES_AQL
    assert '(g.c == "apps" ? t._key : t.connectorId)' in module._LOCK_NODES_AQL
    # a connector with no app document locks its org's instead, and a node with no lock document at all fails the statement
    assert 'DOCUMENT(CONCAT("apps/", app)) != null' in module._LOCK_NODES_AQL
    head, _ = ArangoHTTPProvider._app_lock_aql([("users", "u", "records", "r")])
    assert "ASSERT(LENGTH(lock_missing) == 0" in head and "lock_checked ?" in head


def test_a_grant_inserted_into_a_node_with_no_document_fails_the_statement() -> None:
    """The writer creating a node locks by what it wrote; one that cannot see the node yet would lock another document."""
    head, binds = ArangoHTTPProvider._app_lock_aql([("users", "u", "records", "r")], inserts=[("records", "r"), ("records", "n")])
    assert binds["lock_targets"] == [{"c": "records", "k": "n", "i": True}, {"c": "records", "k": "r", "i": True}]
    assert "unseen: t == null AND g.i == true" in module._LOCK_NODES_AQL
    assert f'ASSERT(LENGTH(lock_unseen) == 0, "{module._NO_NODE}")' in head


async def test_a_grant_into_a_node_with_no_document_is_refused_not_written(provider: ArangoHTTPProvider) -> None:
    provider.http_client.execute_aql = AsyncMock(side_effect=[Exception(
        'Query failed (status=400): {"errorNum":1598,"errorMessage":"' + module._NO_NODE + '"}')])
    edge = {"from_id": "u", "from_collection": "users", "to_id": "r", "to_collection": "records", "type": "USER", "role": "READER"}
    with pytest.raises(GraphWriteError, match="no document"):
        await provider.batch_create_edges([edge], "permission", "t0")
    assert provider.http_client.execute_aql.await_count == 1


async def test_a_grant_with_no_lock_document_is_refused_not_written(provider: ArangoHTTPProvider) -> None:
    provider.http_client.execute_aql = AsyncMock(side_effect=[Exception(
        'Query failed (status=400): {"errorNum":1598,"errorMessage":"' + module._NO_LOCK + '"}')])
    with pytest.raises(GraphWriteError, match="not written"):
        await provider._run_under_app_lock("RETURN 1", {}, [("users", "u", "records", "r")], set(), "t0")
    assert provider.http_client.execute_aql.await_count == 1


def test_a_removal_takes_the_locks_that_exist_and_does_not_require_one() -> None:
    grant = [("users", "u", "records", "r")]
    head, binds = ArangoHTTPProvider._app_lock_aql(grant, required=False)
    assert "ASSERT(" not in head and "lock_checked" not in head
    assert "LET lock_orgs" in head and "LET lock_apps" in head and binds == ArangoHTTPProvider._app_lock_aql(grant)[1]


@pytest.mark.parametrize(("method", "args", "refused_without_a_lock"), [
    ("delete_edge", ("u", "users", "r", "records", "permission"), False),
    ("batch_delete_edges", ([{"from_id": "u", "from_collection": "users", "to_id": "r", "to_collection": "records"}], "permission"), False),
    ("delete_edges_from", ("u", "users", "permission"), False),
    ("delete_edges_to", ("r", "records", "permission"), False),
    ("delete_all_edges_for_node", ("records/r", "permission"), False),
    ("delete_edges_between_collections", ("u", "users", "permission", "records"), False),
    ("remove_user_access_to_connector", ("a", "u"), False),
    ("delete_team_member_edges", ("t", ["u"]), False),
    ("delete_all_team_permissions", ("t",), False),
    ("update_edge", ("users/u", "records/r", {"role": "READER"}, "permission"), True),
    ("batch_update_team_member_roles", ("t", [{"userId": "u", "role": "READER"}], 1), True),
])
async def test_only_a_write_that_adds_or_changes_a_grant_is_refused_without_a_lock(
        provider: ArangoHTTPProvider, method: str, args: tuple, refused_without_a_lock: bool) -> None:
    """A deleted account's grants go even when one of the nodes has neither its app nor its org any more."""
    sent = []

    async def answer(query: str, *_: object, **__: object) -> list:
        sent.append(query)
        return [{"rows": [], "locked": []}] if "lock_apps" in query else ["records/r"]
    provider.http_client.execute_aql = answer
    await getattr(provider, method)(*args, transaction="t0")
    [lock] = [q for q in sent if "lock_apps" in q]
    assert ("ASSERT(" in lock) is refused_without_a_lock


async def test_an_org_grant_written_alone_still_takes_its_nodes_lock(provider: ArangoHTTPProvider) -> None:
    provider.http_client.execute_aql = AsyncMock(return_value=[{"rows": [], "locked": ["app1"]}])
    edge = {"from_id": "o", "from_collection": "organizations", "to_id": "r", "to_collection": "records", "type": "ORG", "role": "READER"}
    await provider.batch_create_edges([edge], "permission", "t0")
    statement, binds = provider.http_client.execute_aql.await_args.args[:2]
    assert "LET lock_apps" in statement and binds["lock_targets"] == [{"c": "records", "k": "r", "i": True}]


async def test_a_revoke_holds_the_lock_before_it_deletes(provider: ArangoHTTPProvider) -> None:
    sent = []

    async def answer(q: str, *_: object, **__: object) -> list:
        sent.append(q)
        return [{"rows": [], "locked": ["app1"]}] if "lock_apps" in q else [1]
    provider.http_client.execute_aql = answer
    await provider.delete_edges_to("r", "records", "permission", "t0")
    assert "lock_apps" in sent[0] and "REMOVE edge" in sent[1]


async def test_a_grant_write_without_a_transaction_runs_in_one_of_its_own_that_holds_the_lock(provider: ArangoHTTPProvider) -> None:
    provider.http_client.execute_aql = AsyncMock(side_effect=[HELD, [{"rows": [], "locked": ["app1"]}], [1]])
    await provider.delete_edge("u", "users", "r", "records", "permission")
    assert [c.args[0] for c in provider.http_client.abort_transaction.await_args_list] == ["t1"]
    provider.http_client.commit_transaction.assert_awaited_once_with("t2")
    assert provider.http_client.execute_aql.await_args_list[-1].kwargs["txn_id"] == "t2"


async def test_a_conflict_at_a_grant_notes_its_lock_documents_for_the_next_attempt_of_the_same_work(provider: ArangoHTTPProvider) -> None:
    provider.http_client.execute_aql = AsyncMock(side_effect=[HELD, ["apps/a1", "organizations/o1"]])
    with retried_work():
        with pytest.raises(Exception, match="1200"):
            await provider._run_under_app_lock("RETURN 1", {}, [("users", "u", "records", "r")], set(), "t0")
        noted = provider.http_client.execute_aql.await_args_list[1]
        assert noted.kwargs["txn_id"] == "t0"
        assert noted.args[1]["lock_targets"] == [{"c": "records", "k": "r", "i": False}]
        assert module._LOCKS_LOST.get() == (work(), {"apps/a1", "organizations/o1"})


async def test_a_conflict_that_no_runner_retries_notes_nothing(provider: ArangoHTTPProvider) -> None:
    provider.http_client.execute_aql = AsyncMock(side_effect=[HELD])
    with pytest.raises(Exception, match="1200"):
        await provider._run_under_app_lock("RETURN 1", {}, [("users", "u", "records", "r")], set(), "t0")
    assert module._LOCKS_LOST.get() is None


async def test_the_next_attempt_takes_the_lost_locks_first_and_begins_again_while_they_are_held(provider: ArangoHTTPProvider) -> None:
    with retried_work():
        module._LOCKS_LOST.set((work(), frozenset({"apps/a1", "organizations/o1"})))
        provider.http_client.execute_aql = AsyncMock(side_effect=[HELD, HELD, [["o1", "a1"]]])
        assert await provider.begin_transaction(["records"], WRITE) == "t3"
    assert [c.args[0] for c in provider.http_client.abort_transaction.await_args_list] == ["t1", "t2"]
    lock = provider.http_client.execute_aql.await_args_list[-1]
    assert lock.kwargs["txn_id"] == "t3" and lock.args[1] == {"orgs": ["o1"], "apps": ["a1"]}
    assert "REPLACE d" in lock.args[0]
    assert module._LOCKS_LOST.get() is None
    assert provider._held("t3") == {"o1", "a1"}


async def test_a_note_left_by_work_that_gave_up_does_not_hold_up_other_work(provider: ArangoHTTPProvider) -> None:
    with retried_work():
        module._LOCKS_LOST.set((work(), frozenset({"apps/a1"})))
    with retried_work():      # the task's next, unrelated work
        assert await provider.begin_transaction(["records"], WRITE) == "t1"
    provider.http_client.execute_aql.assert_not_awaited()


async def test_past_the_wait_the_conflict_is_raised_and_the_locks_stay_noted(provider: ArangoHTTPProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_LOCK_WAIT_SECONDS", 0.0)
    with retried_work():
        note = (work(), frozenset({"apps/a1"}))
        module._LOCKS_LOST.set(note)
        provider.http_client.execute_aql = AsyncMock(side_effect=[HELD])
        with pytest.raises(Exception, match="1200"):
            await provider.begin_transaction(["records"], WRITE)
        assert module._LOCKS_LOST.get() == note
    provider.http_client.abort_transaction.assert_awaited_once_with("t1")


async def test_a_long_wait_for_a_lock_is_said_once(provider: ArangoHTTPProvider, monkeypatch: pytest.MonkeyPatch,
                                                   caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(module, "_LOCK_WAIT_LOGGED", 0.0)
    with retried_work(), caplog.at_level(logging.WARNING, logger="arango-grant-lock-test"):
        module._LOCKS_LOST.set((work(), frozenset({"apps/a1"})))
        provider.http_client.execute_aql = AsyncMock(side_effect=[HELD, [["a1"]]])
        await provider.begin_transaction(["records"], WRITE)
    line = logged_line(caplog.records, logging.WARNING, "graph.grant_lock.waited")
    assert line.taken is True and line.locks == 1


async def test_any_other_failure_of_the_lock_is_raised_at_once(provider: ArangoHTTPProvider) -> None:
    with retried_work():
        module._LOCKS_LOST.set((work(), frozenset({"apps/a1"})))
        provider.http_client.execute_aql = AsyncMock(side_effect=[OTHER])
        with pytest.raises(Exception, match="1579"):
            await provider.begin_transaction(["records"], WRITE)
    provider.http_client.begin_transaction.assert_awaited_once()
    provider.http_client.abort_transaction.assert_awaited_once_with("t1")


async def test_a_transaction_that_cannot_write_the_lock_documents_begins_as_it_is(provider: ArangoHTTPProvider) -> None:
    with retried_work():
        module._LOCKS_LOST.set((work(), frozenset({"apps/a1"})))
        assert await provider.begin_transaction(["records"], ["records"]) == "t1"
    provider.http_client.execute_aql.assert_not_awaited()


async def _mark_deleting(p: ArangoHTTPProvider, collection: str = "apps") -> list[str]:
    return await p.update_nodes_if(collection, {"a1": {"status": "DELETING"}}, [Cond("status", EQ, "SYNCING")])


async def test_a_conditional_write_of_an_app_asks_again_in_new_transactions_while_a_sync_holds_it(provider: ArangoHTTPProvider) -> None:
    """Well past the six tries it had: a sync's slice holds the document for many seconds."""
    provider.http_client.execute_aql = AsyncMock(side_effect=[*[HELD] * 200, ["a1"]])
    provider.http_client.begin_transaction = AsyncMock(side_effect=[f"t{n}" for n in range(1, 300)])

    assert await _mark_deleting(provider) == ["a1"]

    assert [c.kwargs["txn_id"] for c in provider.http_client.execute_aql.await_args_list] == [f"t{n}" for n in range(1, 202)]
    assert [c.args[0] for c in provider.http_client.abort_transaction.await_args_list] == [f"t{n}" for n in range(1, 201)]
    provider.http_client.commit_transaction.assert_awaited_once_with("t201")
    waits = [c.args[0] for c in module.asyncio.sleep.await_args_list]
    assert max(waits) <= 0.03, "the sync leaves the document free for some 50 ms: a longer wait misses it"


async def test_a_conditional_write_of_an_app_gives_up_past_the_request_wait(provider: ArangoHTTPProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_REQUEST_LOCK_WAIT_SECONDS", 0.0)
    provider.http_client.execute_aql = AsyncMock(side_effect=[HELD])
    with pytest.raises(Exception, match="1200"):
        await _mark_deleting(provider)
    provider.http_client.abort_transaction.assert_awaited_once_with("t1")
    provider.http_client.commit_transaction.assert_not_awaited()


async def test_a_conditional_write_of_an_app_raises_any_other_failure_at_once(provider: ArangoHTTPProvider) -> None:
    provider.http_client.execute_aql = AsyncMock(side_effect=[OTHER])
    with pytest.raises(Exception, match="1579"):
        await _mark_deleting(provider)
    provider.http_client.abort_transaction.assert_awaited_once_with("t1")


async def test_a_conditional_write_of_a_record_stays_one_statement_of_its_own(provider: ArangoHTTPProvider) -> None:
    provider.http_client.execute_aql = AsyncMock(side_effect=[HELD, ["a1"]])
    assert await _mark_deleting(provider, "records") == ["a1"]
    provider.http_client.begin_transaction.assert_not_awaited()


class _Hangs:
    """A server call that is still open when its caller is cancelled."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()

    async def __call__(self, *_: object, **__: object) -> None:
        self.reached.set()
        await asyncio.Event().wait()


async def _cancelled_at(hangs: _Hangs, work_: asyncio.Task) -> None:
    await hangs.reached.wait()
    work_.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work_


@pytest.mark.parametrize("step", ["execute_aql", "commit_transaction"])
async def test_a_cancelled_conditional_write_of_an_app_ends_its_transaction(provider: ArangoHTTPProvider, step: str) -> None:
    """The request is gone, but the document stays locked for everyone until the server drops the transaction."""
    hangs = _Hangs()
    setattr(provider.http_client, step, hangs)
    await _cancelled_at(hangs, asyncio.create_task(_mark_deleting(provider)))
    provider.http_client.abort_transaction.assert_awaited_once_with("t1")
    provider.http_client.begin_transaction.assert_awaited_once()


async def test_a_begin_cancelled_while_it_takes_the_lost_locks_ends_its_transaction(provider: ArangoHTTPProvider) -> None:
    provider.http_client.execute_aql = hangs = _Hangs()
    with retried_work():
        module._LOCKS_LOST.set((work(), frozenset({"apps/a1"})))
        await _cancelled_at(hangs, asyncio.create_task(provider.begin_transaction(["records"], WRITE)))
    provider.http_client.abort_transaction.assert_awaited_once_with("t1")


@pytest.mark.parametrize("collection", ["apps", "organizations"])
async def test_a_lock_document_is_updated_on_a_store_that_cannot_make_the_deletion_log(provider: ArangoHTTPProvider, collection: str) -> None:
    """A delete marks its connector so. The mark logs no deletion, so it must not fail on the collections a delete needs."""
    provider._ensure_deletion_log.side_effect = RuntimeError("the deletion log collection could not be created")
    provider.http_client.execute_aql = AsyncMock(return_value=["k"])
    assert await provider.update_nodes_if(collection, {"k": {"status": "DELETING"}}, [Cond("status", EQ, "SYNCING")]) == ["k"]
    provider.http_client.begin_transaction.assert_awaited_once_with([], ["apps", "organizations"])
    provider.http_client.commit_transaction.assert_awaited_once()


async def test_an_app_that_comes_or_goes_writes_its_orgs_document_in_the_same_transaction(provider: ArangoHTTPProvider) -> None:
    """Whether an app has a document decides its records' lock (the app's or the org's): its making and its removal take the org's too."""
    sent = []

    async def answer(q: str, binds: dict, *_: object, **kw: object) -> list:
        sent.append((q, binds, kw.get("txn_id")))
        return ["o1"] if "lock_apps" in q or "lock_orgs" in q else [1]
    provider.http_client.execute_aql = answer
    provider.http_client.batch_insert_documents = AsyncMock(return_value={"errors": 0})
    await provider.batch_upsert_nodes([{"id": "a1", "orgId": "o1", "name": "a"}], "apps", "t0")
    (read, binds, txn), (lock, held, txn2) = sent[:2]
    assert txn == txn2 == "t0" and "REPLACE" not in read and binds["lock_apps"] == [{"k": "a1", "o": "o1"}] and binds["stored"] is False
    assert "REPLACE d WITH UNSET" in lock and "IN organizations" in lock and held == {"orgs": ["o1"]}
    assert provider.http_client.batch_insert_documents.await_args.kwargs["txn_id"] == "t0"
    provider.http_client.batch_delete_documents = AsyncMock(return_value=1)
    sent.clear()
    provider._forget_held("t1")
    await provider.delete_nodes(["a1"], "apps", "t1")
    assert sent[0][1]["stored"] is True and sent[0][2] == "t1" and "lock_orgs" in sent[1][0]


async def test_a_write_of_an_app_that_is_already_there_writes_no_org(provider: ArangoHTTPProvider) -> None:
    """A status write of a stored app reads, finds nothing to lock and writes no org (its transaction may not declare organizations)."""
    provider.http_client.execute_aql = AsyncMock(return_value=[])
    provider.http_client.batch_insert_documents = AsyncMock(return_value={"errors": 0})
    await provider.batch_upsert_nodes([{"id": "a1", "orgId": "o1", "name": "a"}], "apps", "t0")
    assert provider.http_client.execute_aql.await_count == 1
    assert "REPLACE" not in provider.http_client.execute_aql.await_args.args[0]


def test_a_transaction_that_removes_apps_with_their_edges_may_write_their_orgs() -> None:
    """An app removed writes its org's document in the same transaction (_lock_orgs_of_apps): delete_nodes_and_edges declares it."""
    assert module._APP_LOCKS == {"apps": ("organizations",)}


async def test_a_cancelled_write_gives_its_locks_back_and_is_not_tried_again(provider: ArangoHTTPProvider) -> None:
    provider._begin = AsyncMock(return_value="t1")
    provider.rollback_transaction, provider.commit_transaction = AsyncMock(), AsyncMock()
    holding = asyncio.Event()

    async def write(_txn: str) -> None:
        holding.set()
        await asyncio.Event().wait()

    running = asyncio.create_task(provider._in_grant_transaction([], write))
    await holding.wait()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    provider.rollback_transaction.assert_awaited_once_with("t1")
    provider.commit_transaction.assert_not_awaited()
    provider._begin.assert_awaited_once()


async def _cancelled(work: asyncio.Task[object], holding: asyncio.Event) -> None:
    await holding.wait()
    work.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work


async def test_a_stalled_abort_does_not_hold_up_the_cancellation_and_goes_on(
    provider: ArangoHTTPProvider, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "_ABORT_WAIT_SECONDS", 0.01, raising=False)
    holding, answer, aborted = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def abort(_txn: str) -> None:
        await answer.wait()
        aborted.set()

    async def write(_txn: str) -> None:
        holding.set()
        await asyncio.Event().wait()

    provider.http_client.abort_transaction = abort
    running = asyncio.create_task(provider._in_grant_transaction([], write))
    await holding.wait()
    running.cancel()
    done, _ = await asyncio.wait({running}, timeout=2)      # not wait_for: its own cancellation would end a held-up write too
    assert done == {running} and running.cancelled()
    assert not aborted.is_set()
    answer.set()
    await asyncio.wait_for(aborted.wait(), 5)


async def test_a_cancelled_wait_for_the_locks_gives_the_transaction_back(provider: ArangoHTTPProvider) -> None:
    holding = asyncio.Event()

    async def take(*_a: object, **_k: object) -> list:
        holding.set()
        return await asyncio.Event().wait()

    provider.http_client.execute_aql = take
    await _cancelled(asyncio.create_task(provider._begin_holding([], WRITE, frozenset({"organizations/o"}))), holding)
    provider.http_client.abort_transaction.assert_awaited_once_with("t1")


async def test_a_cancelled_move_of_a_knowledge_base_gives_its_locks_back(provider: ArangoHTTPProvider) -> None:
    holding = asyncio.Event()

    async def upsert(*_a: object, **_k: object) -> None:
        holding.set()
        await asyncio.Event().wait()

    provider.execute_query = AsyncMock(return_value=[[]])
    provider._begin_holding = AsyncMock(return_value="t1")
    provider.batch_upsert_nodes = upsert
    move = provider.migrate_legacy_kb_to_app(kb_record_group={"_key": "kb1"}, org_id="o", resolved_creator_key=None)
    await _cancelled(asyncio.create_task(move), holding)
    provider.http_client.abort_transaction.assert_awaited_once_with("t1")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The clock of the wait and of the deadline: only a sleep moves it."""
    clock = ManualClock()
    for user in (module, store_deadline_module):
        monkeypatch.setattr(user, "time", clock)
    return clock


async def test_a_held_connector_is_waited_for_no_longer_than_the_caller_has(
    provider: ArangoHTTPProvider, clock: ManualClock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock(side_effect=clock.advance))
    provider.http_client.execute_aql = AsyncMock(side_effect=HELD)
    provider.http_client.begin_transaction = AsyncMock(return_value="t")
    with store_deadline(15), pytest.raises(Exception, match="1200"):
        await provider.update_nodes_if("apps", {"kb": {"status": "DELETING"}}, [Cond("status", EQ, "IDLE")])
    assert 10 < clock.monotonic() < 20 < module._REQUEST_LOCK_WAIT_SECONDS


async def test_a_transaction_waits_for_its_collections_no_longer_than_the_caller_has(clock: ManualClock) -> None:
    client = ArangoHTTPClient(base_url="http://localhost:8529", username="root", password="x", database="db", logger=MagicMock())
    response = MagicMock(status=201, json=AsyncMock(return_value={"result": {"id": "t"}}))
    session = MagicMock()
    session.post.return_value.__aenter__ = AsyncMock(return_value=response)
    client._get_session = AsyncMock(return_value=session)
    await client.begin_transaction([], ["apps"])
    assert "lockTimeout" not in session.post.call_args.kwargs["json"]
    with store_deadline(clock.monotonic() + 7):
        await client.begin_transaction([], ["apps"])
    assert session.post.call_args.kwargs["json"]["lockTimeout"] == 7
