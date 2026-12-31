"""A store that drops its plans under a running process: a refused access check has its statements planned behind it,
with invented values, and no check ever waits for that."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.graph_db_exceptions import KnowledgeHubListingBusy
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.db_query_log import query_ended, slow_queries_untold
from tests.support.eventually import until
from tests.support.log_capture import failure_line
from tests.support.settle import settle

STATEMENTS = [f"MATCH (u:User {{id: $user_key}}) RETURN u.id AS s{n}" for n in range(3)]
LIMIT = 0.05


def plan(statement: str, user: str) -> tuple[str, int]:
    """2 to 10 characters are one size class, 11 to 100 the next."""
    return statement, len(str(len(user) - 1))


class Store:
    """A store with a plan cache: a run of a statement it has no plan for takes longer than a check's limit and keeps none;
    ``EXPLAIN`` under a long limit keeps the plan. A plan is one of a text and the size class of the id it is asked with. While ``dead`` is set, those long-limit calls are never answered; while
    ``dead_run`` is, the long-limit runs are not."""

    def __init__(self) -> None:
        self.cached: set[tuple[str, int]] = set()
        self.calls: list[tuple[str, dict[str, Any], float]] = []
        self.dead = False
        self.dead_run = False

    async def execute_query(self, query: str, parameters: dict[str, Any] | None = None, txn_id: str | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
        if "queryJmx" in query:
            return [{"started": 1}]
        limit = kw["timeout"]
        self.calls.append((query, parameters, limit))
        statement = plan(next(s for s in STATEMENTS if s in query), parameters["user_key"])
        if "EXPLAIN" in query:
            if self.dead and limit > 1:
                await asyncio.Event().wait()
            self.cached.add(statement)
            return []
        if self.dead_run and limit > 1:
            await asyncio.Event().wait()
        if statement not in self.cached:
            await asyncio.sleep(limit)
            raise TimeoutError
        return [{"user": parameters["user_key"]}]


def provider(store: Store) -> Neo4jProvider:
    p = object.__new__(Neo4jProvider)  # the run paths need no connection, only these two
    p.client = store
    p.logger = MagicMock(spec=logging.Logger)
    return p


async def check(p: Neo4jProvider, user: str) -> bool:
    """The statements of one access check, each under the caller's limit."""
    try:
        for statement in STATEMENTS:
            assert await p._kh_run(statement, {"user_key": user}, None, timeout=LIMIT) == [{"user": user}]
    except (KnowledgeHubListingBusy, TimeoutError):
        return False
    return True


def planned_behind(store: Store) -> list[tuple[str, dict[str, Any], float]]:
    return [call for call in store.calls if call[2] in (Neo4jProvider._KH_BEHIND_PLAN_S, Neo4jProvider._KH_BEHIND_RUN_S)]


async def planning_is_out(store: Store) -> bool:
    """Each statement's planning has reached the store."""
    return await until(lambda: len(planned_behind(store)) >= len(STATEMENTS))


async def planning_ended(p: Neo4jProvider) -> None:
    await settle(asyncio.gather(*(entry[3] for entry in p._kh_limited().values() if entry[3] is not None)))


async def answered_within(p: Neo4jProvider, tries: int, user: str = "alice") -> bool:
    for _ in range(tries):
        if await settle(check(p, user)):
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.mark.asyncio
async def test_checks_come_back_after_the_store_dropped_its_plans() -> None:
    store = Store()
    p = provider(store)
    assert await answered_within(p, 3)
    store.cached.clear()

    assert not await settle(check(p, "alice"))
    assert await answered_within(p, 3), "no answer after the plans were dropped"


@pytest.mark.asyncio
async def test_ids_of_another_length_come_back_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store plans a statement again for ids of another size class: each of those plans is made behind a refusal."""
    monkeypatch.setattr(Neo4jProvider, "_KH_BEHIND_EVERY_S", 0.0)
    store = Store()
    p = provider(store)
    short, long = "alice", "an-id-of-thirty-six-characters-in-all"
    assert await answered_within(p, 3, short) and await answered_within(p, 5, long)
    store.cached.clear()

    assert not await settle(check(p, long))
    await planning_ended(p)

    assert store.cached == {plan(s, user) for s in STATEMENTS for user in (short, long)}
    assert await settle(check(p, long)) and await settle(check(p, short))


@pytest.mark.asyncio
async def test_a_planning_nobody_waits_for_never_replaces_the_driver() -> None:
    """Replacing it ends every other statement and transaction on it."""
    store = MagicMock()
    store.execute_query = AsyncMock(return_value=[])
    await provider(store)._kh_plan_behind(STATEMENTS[0], {"user_key": "-----"})
    assert [call.kwargs["may_rebuild"] for call in store.execute_query.await_args_list] == [False, False]


@pytest.mark.asyncio
async def test_a_planning_that_never_answers_holds_no_check_back() -> None:
    store = Store()
    p = provider(store)
    assert await answered_within(p, 3)
    store.cached.clear()
    store.dead = True
    assert not await settle(check(p, "alice"))  # what it starts behind it hangs
    assert await planning_is_out(store), "no planning is out: the case proves nothing"

    # The connections are fine again and the store has its plans: the hung planning is still out, and nobody waits for it.
    store.cached.update(plan(s, "user-1") for s in STATEMENTS)
    assert all(await settle(asyncio.gather(*(check(p, f"user-{n % 10}") for n in range(20)))))


@pytest.mark.asyncio
async def test_a_later_refusal_plans_again_past_a_hung_planning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Neo4jProvider, "_KH_BEHIND_EVERY_S", 0.0)
    store = Store()
    p = provider(store)
    assert await answered_within(p, 3)
    store.cached.clear()
    store.dead = True
    assert not await settle(check(p, "alice"))
    assert await planning_is_out(store)  # on a connection that will never answer
    store.dead = False
    for entry in p._kh_limited().values():
        entry[2] -= Neo4jProvider._KH_BEHIND_HUNG_S  # as if that long had passed

    assert not await settle(check(p, "alice"))
    assert await answered_within(p, 3)


@pytest.mark.asyncio
async def test_a_planning_still_out_is_not_started_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Neo4jProvider, "_KH_BEHIND_EVERY_S", 0.0)  # only the planning that is out holds the next one back
    store = Store()
    p = provider(store)
    assert await answered_within(p, 3)
    store.cached.clear()
    store.dead = True  # a planning that takes long: none of them ends during the test

    for _ in range(5):
        assert not await settle(check(p, "alice"))
        assert await planning_is_out(store)

    assert len(planned_behind(store)) == len(STATEMENTS), "a statement was planned again while its planning was out"


@pytest.mark.asyncio
async def test_many_refusals_at_once_plan_each_statement_once() -> None:
    store = Store()
    p = provider(store)
    assert await answered_within(p, 3)
    store.cached.clear()

    await settle(asyncio.gather(*(check(p, f"user-{n % 10}") for n in range(20))))
    await planning_ended(p)

    assert sorted(query for query, _, _ in planned_behind(store)) == sorted(
        text for s in STATEMENTS for text in (p._kh_explain(s), p._kh_text(s)))


@pytest.mark.asyncio
async def test_planning_behind_a_refusal_asks_about_nobody() -> None:
    store = Store()
    p = provider(store)
    assert await answered_within(p, 3)
    store.cached.clear()

    await settle(check(p, "alice"))
    await planning_ended(p)

    behind = planned_behind(store)
    assert behind
    assert all(parameters == {"user_key": "-----"} for _, parameters, _ in behind)  # same length, an id nothing has


@pytest.mark.parametrize("step", ["explain", "run"])
@pytest.mark.asyncio
async def test_each_call_behind_a_refusal_is_ended_by_the_client(
    step: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(Neo4jProvider, "_KH_BEHIND_PLAN_S", 1.1)
    monkeypatch.setattr(Neo4jProvider, "_KH_BEHIND_RUN_S", 1.2)
    store = Store()
    p = provider(store)
    p.logger = logging.getLogger("kh-plan-behind-test")
    store.dead, store.dead_run = step == "explain", step == "run"

    with caplog.at_level(logging.WARNING, logger=p.logger.name):
        await settle(p._kh_plan_behind(STATEMENTS[0], {"user_key": "-----"}))

    fields = failure_line(caplog.records, "graph.provider.step_failed", "timeout", logging.WARNING, STATEMENTS[0])
    assert (fields["op"], fields["step"]) == ("_kh_plan_behind", step)
    assert len(store.calls) == (1 if step == "explain" else 2)


@pytest.mark.asyncio
async def test_a_check_given_up_from_outside_is_planned_behind_too() -> None:
    store = Store()
    p = provider(store)
    assert await answered_within(p, 3)
    store.cached.clear()

    # The caller's own wait ends first, long before the statement's limit: the statement ends by cancellation.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(p._kh_run(STATEMENTS[0], {"user_key": "alice"}, None, timeout=5.0), LIMIT)

    assert await until(lambda: bool(planned_behind(store))), "a check ended from outside started no planning"


@pytest.mark.asyncio
@pytest.mark.parametrize("behind", [True, False])
async def test_a_statement_whose_caller_gives_up_from_outside_comes_back(behind: bool) -> None:
    """Who somebody is and what they reach is read without a limit of its own, by answers that have a few seconds. Any other
    statement that is given up is not planned for that: it may be a listing somebody left."""
    store = Store()
    p = provider(store)

    async def asked() -> bool:
        try:
            await asyncio.wait_for(p._kh_run(STATEMENTS[0], {"user_key": "alice"}, None, behind=behind), LIMIT)
        except TimeoutError:
            return False
        return True

    assert await settle(asked())
    store.cached.clear()
    assert not await settle(asked())
    await planning_ended(p)
    assert await settle(asked()) is behind
    assert bool(planned_behind(store)) is behind


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["get_entity_access_context", "get_knowledge_hub_access_v3"])
async def test_who_somebody_is_is_such_a_statement(read: str, monkeypatch: pytest.MonkeyPatch) -> None:
    p = provider(Store())
    asked = AsyncMock(return_value=[])
    monkeypatch.setattr(p, "_kh_query", asked)
    await getattr(p, read)("alice", "org")
    assert asked.await_args.kwargs["behind"] is True


@pytest.mark.asyncio
async def test_a_statement_whose_planning_is_out_is_not_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    """Others refused meanwhile push out only what has ended: forgotten, it would be planned a second time beside the first."""
    monkeypatch.setattr(Neo4jProvider, "_KH_BEHIND_STATEMENTS", 1)
    store = Store()
    p = provider(store)
    store.cached = {plan(s, "alice") for s in STATEMENTS}
    p._kh_plans()[1].update(await _keys(p))
    store.cached.clear()
    store.dead = True

    async def refused(statement: str) -> None:
        with pytest.raises((KnowledgeHubListingBusy, TimeoutError)):
            await settle(p._kh_run(statement, {"user_key": "alice"}, None, timeout=LIMIT))
        await asyncio.sleep(0)

    await refused(STATEMENTS[0])
    await refused(STATEMENTS[1])
    await refused(STATEMENTS[0])
    out = [query for query, _, _ in planned_behind(store)]
    assert sorted(out) == sorted(p._kh_explain(s) for s in STATEMENTS[:2])


async def _keys(p: Neo4jProvider) -> set[str]:
    """Runs each statement once, so that this process counts it as planned."""
    for statement in STATEMENTS:
        await settle(p._kh_run(statement, {"user_key": "alice"}, None))
    return set(p._kh_plans()[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("untold", [False, True])
async def test_the_planning_behind_keeps_the_rule_of_its_caller_about_durations(
    caplog: pytest.LogCaptureFixture, untold: bool,
) -> None:
    """Read from the log's own record: behind a caller whose work must not say how long it took nothing says it."""
    client = logging.getLogger("a client of the store")

    class Recorded(Store):
        async def execute_query(self, query: str, parameters: dict[str, Any] | None = None, txn_id: str | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
            got = await super().execute_query(query, parameters, txn_id, **kw)
            if kw["timeout"] in (Neo4jProvider._KH_BEHIND_PLAN_S, Neo4jProvider._KH_BEHIND_RUN_S):
                query_ended(client, "neo4j", "execute_query", time.perf_counter() - 60,
                            describe=lambda _: (None, "unavailable", {}, True), skip=())
            return got

    store = Recorded()
    p = provider(store)
    assert await answered_within(p, 3)
    store.cached.clear()
    caplog.set_level(logging.WARNING)
    with slow_queries_untold() if untold else contextlib.nullcontext():
        assert not await settle(check(p, "alice"))
    await planning_ended(p)
    said = [r.getMessage() for r in caplog.records if r.name == client.name]
    assert set(said) == (set() if untold else {"db.query.slow"})
