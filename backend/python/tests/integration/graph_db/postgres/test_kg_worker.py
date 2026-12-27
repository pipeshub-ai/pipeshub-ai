"""The projection worker: woken by a notification at the writer's commit, with a safety poll; a projection that gives up is retried further apart each time."""
from __future__ import annotations

import asyncio
import os
import time

import pytest

from app.services.graph_db.postgres.kg import drainer
from app.services.graph_db.postgres.kg.worker import KgWorker

from .kg_fresh import differences
from .pg_support import new_org
from .test_kg_derivation import ctx, prov
from .test_kg_projection_races import OPS, world2

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]


@pytest.fixture(autouse=True)
def projection_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PG_KG_PROJECT", "1")
    monkeypatch.delenv("PG_KG_FLUSH", raising=False)


async def log_rows(p, org: str) -> int:
    async def go(tx) -> int:
        return await tx.fetchval("SELECT count(*) FROM kg.graph_changes WHERE org_id = $1", org)
    with ctx(org):
        return await p._q(go, None)


async def until(cond, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        ok = cond()
        if (await ok) if asyncio.iscoroutine(ok) else ok:
            return True
        await asyncio.sleep(0.05)
    return False


async def test_a_notification_wakes_the_worker_long_before_its_poll(pg_db) -> None:
    p, org = prov(pg_db), new_org()

    async def orgs() -> list[str]:
        return [org]
    worker = KgWorker(pg_db, orgs, dsn=_listen_dsn(), poll_s=3600)                      # only a notification can wake it in time
    worker.start()
    try:
        assert await until(lambda: worker.passes >= 1, 20)                               # the worker looked once and sleeps
        await world2(p, org)
        for op in OPS[5:9]:
            await op(p, org)

        async def empty() -> bool:
            return await log_rows(p, org) == 0
        assert await until(empty, 20), "the worker did not wake"
    finally:
        await worker.stop()
    assert not await differences(p, org)


async def test_without_a_listener_the_poll_finds_the_log(pg_db) -> None:
    p, org = prov(pg_db), new_org()

    async def orgs() -> list[str]:
        return [org]
    await world2(p, org)
    worker = KgWorker(pg_db, orgs, dsn=None, poll_s=0.2)
    worker.start()
    try:
        async def empty() -> bool:
            return await log_rows(p, org) == 0
        assert await until(empty, 20)
    finally:
        await worker.stop()
    assert not await differences(p, org)


async def test_a_worker_whose_projection_gives_up_keeps_the_log_and_finishes_once_it_can(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    real, calls = drainer.project, {"n": 0}

    async def flaky(*a: object, **k: object) -> object:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("the projection kept reaching connectors it had not locked")
        return await real(*a, **k)
    monkeypatch.setattr(drainer, "project", flaky)

    async def orgs() -> list[str]:
        return [org]
    worker = KgWorker(pg_db, orgs, dsn=None, poll_s=1.0)
    worker.start()
    try:
        async def empty() -> bool:
            return await log_rows(p, org) == 0
        assert await until(empty, 30)
    finally:
        await worker.stop()
    assert calls["n"] >= 3 and not await differences(p, org)


async def test_the_worker_folds_the_counters_and_counts_each_connector_whole(pg_db) -> None:
    """kg.counts: the worker's passes leave no delta unfolded, count every connector it knows whole once, and the counters are count(*) of what they count."""
    from .test_kg_counts import state
    p, org = prov(pg_db), new_org()
    await world2(p, org)

    async def orgs() -> list[str]:
        return [org]

    async def settled() -> bool:
        async def go(tx) -> bool:
            return await tx.fetchval("""SELECT NOT EXISTS (SELECT 1 FROM kg.counts WHERE org_id = $1 AND NOT folded) AND EXISTS (SELECT 1 FROM kg.projection_state WHERE org_id = $1 AND app_sk <> 0)
                AND NOT EXISTS (SELECT 1 FROM kg.projection_state s WHERE s.org_id = $1 AND s.app_sk <> 0
                                AND NOT EXISTS (SELECT 1 FROM kg.counts c WHERE c.org_id = $1 AND c.app_sk = s.app_sk AND c.facet = 0))""", org)
        with ctx(org):
            return await p._q(go, None)
    worker = KgWorker(pg_db, orgs, dsn=None, poll_s=0.2)
    worker.start()
    try:
        assert await until(settled, 60)
    finally:
        await worker.stop()
    truth, held, unfolded = await state(p, org)
    assert held == truth and unfolded == 0


def _listen_dsn() -> str:
    return os.getenv("PG_LISTEN_URL") or os.environ["PG_CORE_URL"]          # LISTEN needs a direct (session) address, not a transaction pooler


def _listening(worker: KgWorker) -> bool:
    return bool(worker._listeners) and all(ln.healthy() for ln in worker._listeners)


async def _projects_a_write(p, org: str) -> None:
    await world2(p, org)
    for op in OPS[5:9]:
        await op(p, org)

    async def empty() -> bool:
        return await log_rows(p, org) == 0
    assert await until(empty, 10), "the write was not projected"
    assert not await differences(p, org)


async def test_an_idle_worker_with_its_listeners_up_rests_past_its_poll_and_a_write_still_projects(pg_db) -> None:
    p, org = prov(pg_db), new_org()

    async def orgs() -> list[str]:
        return [org]
    worker = KgWorker(pg_db, orgs, dsn=_listen_dsn(), poll_s=0.2)
    woken = [0]
    notified = worker._on_notify

    def counted(payload: str) -> None:                                        # another test's write on the shared database wakes it too
        woken[0] += 1
        notified(payload)
    worker._on_notify = counted  # type: ignore[method-assign]
    worker.start()
    try:
        assert await until(lambda: _listening(worker) and worker.passes >= 1, 20)
        rested, seen = worker.passes, woken[0]
        assert not await until(lambda: worker.passes - rested > 1 + woken[0] - seen, 3), "an idle worker whose listeners are up polled"
        await _projects_a_write(p, org)                                           # the notification at commit wakes it
    finally:
        await worker.stop()


async def test_a_dropped_listener_takes_the_worker_back_to_its_poll_until_it_listens_again(pg_db) -> None:
    import asyncpg

    from app.services.graph_db.postgres.kg.worker import SAFETY_S
    p, org = prov(pg_db), new_org()

    async def orgs() -> list[str]:
        return [org]
    worker = KgWorker(pg_db, orgs, dsn=_listen_dsn(), poll_s=0.2)
    worker.start()
    try:
        assert await until(lambda: _listening(worker) and worker._idle_s(worker._poll) == SAFETY_S, 20)     # up, and its probe came back
        passes = worker.passes
        admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        try:
            cut = await admin.fetchval("SELECT count(*) FILTER (WHERE pg_terminate_backend(pid)) FROM pg_stat_activity "
                                       "WHERE application_name = 'pipeshub-listen' AND datname = current_database()")
        finally:
            await admin.close()
        assert cut >= 1
        assert await until(lambda: worker._idle_s(worker._poll) == worker._poll, 10), "with its listener down the worker did not keep its poll"
        assert await until(lambda: worker.passes > passes, 5), "the lost connection did not end the long wait"
        assert await until(lambda: _listening(worker) and worker._idle_s(worker._poll) == SAFETY_S, 20)
        await _projects_a_write(p, org)
    finally:
        await worker.stop()


async def test_a_listener_that_answers_but_hears_nothing_is_not_trusted_and_the_worker_polls(pg_db) -> None:
    """A LISTEN that succeeds and answers its pings yet hears no notification (behind a transaction pooler; here, on another database of the server,
    where this database's notifications never go): the worker's probe never comes back, so it keeps its poll and a write is still projected in time."""
    from urllib.parse import urlsplit, urlunsplit
    p, org = prov(pg_db), new_org()

    async def orgs() -> list[str]:
        return [org]
    deaf = urlunsplit(urlsplit(_listen_dsn())._replace(path="/postgres"))
    worker = KgWorker(pg_db, orgs, dsn=deaf, poll_s=0.2)
    worker.start()
    try:
        assert await until(lambda: _listening(worker) and worker.passes >= 3, 20), "the worker rested past its poll on a listener that hears nothing"
        assert worker._idle_s(worker._poll) == worker._poll, "a listener that hears nothing was trusted for the long rest"
        await _projects_a_write(p, org)
    finally:
        await worker.stop()
