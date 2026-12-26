"""The store move's steps on a migrated database (``PG_TEST_MIGRATE_URL``, the migrate login, direct): the run's position survives
the row, a row no run can be in is reported with its job, the generation stays a plain number the document store's flip can compare,
and a leader that dies in a step is finished by the next one."""
import os
from collections.abc import AsyncIterator, Callable

import asyncpg
import pytest

from app.migrations.store_migrate.machine import Mode, Position, State
from app.migrations.store_migrate.orchestrator import (
    FREEZE_MARGIN_S,
    Orchestrator,
    Outcome,
    RunCorrupt,
    load_position,
    save_position,
)
from app.migrations.store_migrate.run import KIND, JobsRunStore, Run, asyncpg_url
from tests.support.require_service import missing
from tests.support.store_migrate_fakes import EPOCH, Crash, FakeDocs, FakeStage, World

S = State


def _start(mode: Mode = Mode.ONLINE) -> dict:
    run = Run(0, {"mode": str(mode), "docs_epoch": EPOCH})
    save_position(run, Position(mode, S.PLANNED))
    return run.progress


@pytest.fixture
def url() -> str:
    if not os.environ.get("PG_TEST_MIGRATE_URL"):
        missing("PG_TEST_MIGRATE_URL is not set")
    return os.environ["PG_TEST_MIGRATE_URL"]


async def _sql(url: str, sql: str, *args: object) -> object:
    con = await asyncpg.connect(asyncpg_url(url))
    try:
        return await con.fetchrow(sql, *args)
    finally:
        await con.close()


async def _end_runs(url: str) -> None:
    await _sql(url, "SELECT count(platform.job_finish(j.id, 'cancelled')) FROM platform.jobs j WHERE j.kind = $1 AND j.status = 'running'",
               KIND)


@pytest.fixture
async def stores(url: str) -> AsyncIterator[Callable[[], JobsRunStore]]:
    await _end_runs(url)
    made: list[JobsRunStore] = []

    def make() -> JobsRunStore:
        made.append(JobsRunStore(url, on_lost=lambda: None))   # a watchdog never ends the test process
        return made[-1]

    yield make
    for s in made:
        await s.close()
    await _end_runs(url)


async def test_a_blocked_position_and_its_flags_survive_the_row(stores) -> None:
    a = stores()
    run = await a.attach("install", start=_start())
    p = Position(Mode.ONLINE, S.NEEDS_OPERATOR, docs_flipped=True, blocked_at=S.DRAINED)
    save_position(run, p)
    await a.save(run)
    await a.close()
    again = await stores().attach("install")
    assert load_position(again) == p


async def test_a_row_no_run_can_be_in_is_reported_with_its_job_and_left_alone(stores, url) -> None:
    a = stores()
    run = await a.attach("install", start=_start())
    run.progress.update(state="needs_operator", blocked_at=None)            # a row saved without where it stopped
    await a.save(run)
    await a.close()
    again = await stores().attach("install")
    with pytest.raises(RunCorrupt, match=f"job {run.job}"):
        load_position(again)
    row = await _sql(url, "SELECT progress->>'state' AS state, status FROM platform.jobs WHERE id = $1", run.job)
    assert (row["state"], row["status"]) == ("needs_operator", "running")


async def test_the_generation_is_a_plain_number_the_docs_flip_can_compare_as_text(stores, url) -> None:
    a = stores()
    await a.attach("install", start=_start())
    await a.close()
    run = await stores().attach("install")
    row = await _sql(url, "SELECT jsonb_typeof(progress->'gen') AS t, progress->>'gen' AS g FROM platform.jobs WHERE id = $1", run.job)
    assert (row["t"], row["g"]) == ("number", "2")
    flip = await _sql(url, "SELECT count(*) AS n FROM platform.jobs WHERE id = $1::text::bigint AND kind = $2 AND status = 'running' "
                      "AND progress ->> 'gen' = $3::text", str(run.job), KIND, str(run.gen))  # the docs flip's check; Node sends text
    assert flip["n"] == 1


async def test_a_leader_killed_in_a_step_is_finished_by_the_next_re_running_only_that_act(stores, url) -> None:
    class Row:
        def entering(self) -> None:
            return None

    w = World(Row())                                       # type: ignore[arg-type]
    stages = [FakeDocs("docs", w, max_freeze_s=600.0 + FREEZE_MARGIN_S), FakeStage("graph", w)]

    def orchestrator(store: JobsRunStore, run: Run) -> Orchestrator:
        return Orchestrator(store, run, stages, switch_graph=store.save, window_s=600.0, retry_every=0.01)

    a = stores()
    run = await a.attach("install", start=_start())
    w.after[("graph", "drain")] = [Crash()]
    with pytest.raises(Crash):
        await orchestrator(a, run).drive(confirm_rolled=True, confirm_retire=True)
    await a.close()                                        # the leader's process is gone, and its docs child with it
    w.docs["hold"] = False
    row = await _sql(url, "SELECT progress->'entering'->>'state' AS e, progress->>'state' AS s FROM platform.jobs WHERE id = $1", run.job)
    assert (row["e"], row["s"]) == ("drained", "fenced")    # saved before the act
    b = stores()
    taken = await b.attach("install")
    assert await orchestrator(b, taken).drive(confirm_rolled=True, confirm_retire=True) is Outcome.RETIRED
    calls = [f"{s}.{v}" for s, v in w.calls]
    assert calls.count("graph.drain") == 2 and calls.count("graph.bulk") == 1 and "docs.thaw" in calls
    assert (await _sql(url, "SELECT status FROM platform.jobs WHERE id = $1", run.job))["status"] == "done"


async def test_a_thaw_left_pending_by_a_killed_leader_is_on_the_row_and_runs_before_the_next_freeze(stores, url) -> None:
    class Row:
        def entering(self) -> None:
            return None

    w = World(Row())                                       # type: ignore[arg-type]
    stages = [FakeDocs("docs", w, max_freeze_s=600.0 + FREEZE_MARGIN_S), FakeStage("graph", w)]

    def orchestrator(store: JobsRunStore, run: Run) -> Orchestrator:
        return Orchestrator(store, run, stages, switch_graph=store.save, window_s=600.0, retry_every=0.01)

    a = stores()
    run = await a.attach("install", start=_start())
    w.fault("graph", "freeze", RuntimeError("capture would not freeze"))
    w.fault("graph", "thaw", RuntimeError("the source will not take writes"), Crash())
    with pytest.raises(Crash):
        await orchestrator(a, run).drive(confirm_rolled=True, confirm_retire=True)
    await a.close()
    row = await _sql(url, "SELECT progress->'to_thaw' AS t, (progress->'tries'->>'thaw')::int AS n, progress->>'state' AS s "
                     "FROM platform.jobs WHERE id = $1", run.job)
    assert (row["t"], row["n"], row["s"]) == ('["graph"]', 1, "verified_pre")
    before = len(w.calls)
    b = stores()
    assert await orchestrator(b, await b.attach("install")).drive(confirm_rolled=True, confirm_retire=True) is Outcome.RETIRED
    calls = [f"{s}.{v}" for s, v in w.calls[before:]]
    assert calls[:2] == ["graph.thaw", "docs.freeze"]
