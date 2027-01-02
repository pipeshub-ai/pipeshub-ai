"""A graph store that hangs gets the local-repos reads' graph 503 at CODE_GRAPH_DEADLINE_SECONDS; the writes are never cut.
A failed connector-stats read is the same 503, never zero records."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.api.routes import local_repos
from app.connectors.core.sync.sync_dispatcher import SubmitResult
from tests.support.log_capture import failure_line
from tests.unit.api.routes.test_graph_view_deadline import (
    DEADLINE_S,
    LATE_S,
    Hang,
    send,
)
from tests.unit.api.routes.test_local_repos import (  # noqa: F401 -- the local-repos fixture
    KEY,
    _pushed,
    world,
)

READS = ["/api/v1/local-repos", f"/api/v1/local-repos/{KEY}"]


def _synced(w) -> None:
    w.c.put(f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    c = w.c.post(f"/api/v1/local-repos/{KEY}/commit").json()
    w.registry.instances["c1"].update(lastSyncStartedAtTimestamp=c["lastCommitAt"] + 1,
                                      lastSyncFinishedAtTimestamp=c["lastCommitAt"] + 2, lastSyncOutcome="succeeded")


@pytest.mark.parametrize("path", READS, ids=["list", "status"])
async def test_a_read_answers_the_graph_503_at_the_deadline_when_the_store_hangs(
    world, monkeypatch, caplog, path: str,  # noqa: F811
) -> None:
    caplog.set_level(logging.WARNING)
    _synced(world)
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", str(DEADLINE_S))
    hang = Hang()
    world.graph.get_connector_stats.side_effect = hang.__call__  # AsyncMock awaits only a coroutine function
    res, took = await send(world.app, "GET", path)
    assert res.status_code == 503 and res.headers.get("Retry-After") == "5", res.text
    assert res.json()["detail"]["reasonCode"] == "graph_unavailable"
    assert DEADLINE_S <= took < DEADLINE_S + LATE_S, took
    assert hang.cancelled == 1
    failure_line(caplog.records, "local_repo.graph_deadline_exceeded", "timeout", logging.WARNING)


@pytest.mark.parametrize("path", READS, ids=["list", "status"])
async def test_a_polls_sync_restart_that_hangs_noting_the_follow_up_answers_the_graph_503_at_the_deadline(
    world, monkeypatch, caplog, path: str,  # noqa: F811
) -> None:
    """A poll restarts a sync that has not started; when one started meanwhile, the follow-up is written on the connector's row in the
    graph. That write waits on the store too, so it is inside the read's deadline."""
    caplog.set_level(logging.WARNING)
    _pushed(world, KEY)
    monkeypatch.setattr(local_repos, "REKICK_AFTER_MS", -1)
    raced = SimpleNamespace(submit=AsyncMock(return_value=SubmitResult.DECLINED_RUNNING), is_running=AsyncMock(return_value=False))
    monkeypatch.setattr(local_repos, "get_dispatcher", lambda: raced)
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", str(DEADLINE_S))
    hang = Hang()
    world.graph.update_node = AsyncMock(side_effect=hang.__call__)
    res, took = await send(world.app, "GET", path)
    assert res.status_code == 503 and res.headers.get("Retry-After") == "5", res.text
    assert DEADLINE_S <= took < DEADLINE_S + LATE_S, took
    assert hang.cancelled == 1
    failure_line(caplog.records, "local_repo.graph_deadline_exceeded", "timeout", logging.WARNING)


@pytest.mark.parametrize("path", READS, ids=["list", "status"])
async def test_a_steps_own_timeout_is_not_the_deadline(world, monkeypatch, caplog, path: str) -> None:  # noqa: F811
    """Only the guard's expiry is the graph 503; another TimeoutError stays what it was (an error, not "unavailable")."""
    caplog.set_level(logging.WARNING)
    _synced(world)
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", str(DEADLINE_S))
    world.graph.get_connector_stats.side_effect = TimeoutError("own timeout")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app), base_url="http://t") as client:
        with pytest.raises(TimeoutError, match="own timeout"):
            await client.get(path)
    assert not [r for r in caplog.records if r.getMessage().endswith("_deadline_exceeded")]


async def test_a_write_is_never_cut_by_the_read_deadline(world, monkeypatch) -> None:  # noqa: F811
    """A register (PUT) that is slower than the read deadline still finishes: only the reads are bounded."""
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", str(DEADLINE_S))
    stats = world.graph.get_connector_stats.side_effect

    async def slow(*a: object) -> dict:
        await asyncio.sleep(DEADLINE_S + 0.3)
        return stats(*a)
    _synced(world)
    world.graph.get_connector_stats.side_effect = slow
    res, took = await send(world.app, "PUT", f"/api/v1/local-repos/{KEY}", json={"name": "shop"})
    assert res.status_code == 200 and took > DEADLINE_S, (res.status_code, res.text)


def _slow_instance_reads(world, monkeypatch) -> None:  # noqa: F811
    """Every connector read (``_instance``, the registry) takes longer than the read deadline."""
    get = world.registry.get_connector_instance

    async def slow(**k: object) -> object:
        await asyncio.sleep(DEADLINE_S + 0.3)
        return await get(**k)
    monkeypatch.setattr(world.registry, "get_connector_instance", slow)


async def test_a_commit_is_never_cut_by_the_read_deadline(world, monkeypatch) -> None:  # noqa: F811
    """Its trailing status read waits on the graph too; the commit was queued, so it still answers 202."""
    _synced(world)
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", str(DEADLINE_S))
    _slow_instance_reads(world, monkeypatch)
    res, took = await send(world.app, "POST", f"/api/v1/local-repos/{KEY}/commit")
    assert res.status_code == 202 and took > DEADLINE_S, (res.status_code, res.text)


async def test_a_delete_is_never_cut_by_the_read_deadline(world, monkeypatch) -> None:  # noqa: F811
    _synced(world)
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", str(DEADLINE_S))
    _slow_instance_reads(world, monkeypatch)
    res, took = await send(world.app, "DELETE", f"/api/v1/local-repos/{KEY}")
    assert res.status_code == 202 and took > DEADLINE_S, (res.status_code, res.text)
    assert res.json()["state"] == "deleting"


def test_a_failed_stats_read_is_the_graph_503_never_ready_with_no_records(world) -> None:  # noqa: F811
    """The providers answer a failed stats read with ``success: False``; that is an outage, not an empty repository."""
    _synced(world)
    world.graph.get_connector_stats.side_effect = lambda org, cid: {"success": False, "data": None}
    one = world.c.get(f"/api/v1/local-repos/{KEY}")
    assert one.status_code == 503 and one.headers.get("Retry-After") == "5", one.text
    assert one.json()["detail"]["reasonCode"] == "graph_unavailable"
    listed = world.c.get("/api/v1/local-repos")
    assert listed.status_code == 200
    assert [(r["repoKey"], r["state"], r["reasonCode"]) for r in listed.json()["repos"]] == [(KEY, "unavailable", "graph_unavailable")]


@pytest.mark.parametrize("path", READS, ids=["list", "status"])
def test_a_limit_check_that_cannot_answer_is_the_graph_503_with_its_reason_code(world, path: str) -> None:  # noqa: F811
    """The shared check answers its own string-detail 503; this API's clients read ``detail.reasonCode``."""
    from app.exceptions.graph_db_exceptions import (
        PermissionVerificationUnavailableError,
    )
    from tests.unit.api.routes.test_local_repos import _limited

    _synced(world)
    with patch("app.api.connection_limit.connection_coverage", AsyncMock(side_effect=PermissionVerificationUnavailableError())):
        res = _limited(world).get(path)
    assert (res.status_code, res.headers.get("Retry-After")) == (503, "5"), res.text
    assert res.json()["detail"]["reasonCode"] == "graph_unavailable", res.text
