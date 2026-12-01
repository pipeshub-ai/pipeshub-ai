"""The virtual record guard: one lease per virtual record, shared by point writers, duplicate attaches and deletes."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from app.modules.indexing import vrid_guard
from app.modules.indexing.vrid_guard import (
    guard_virtual_record,
    guard_virtual_records,
    is_guarded,
)
from app.modules.pipeline import leases as leases_mod
from app.modules.pipeline.leases import RecordLeases
from app.modules.transformers import vectorstore
from app.modules.transformers.vectorstore import (
    VectorStore,
    VirtualRecordBusy,
    hold_virtual_record,
)
from tests.support.lease_fakes import OwnedLeases

ORG = "org-1"


def _key(vrid: str) -> str:
    return f"record:vrid:{ORG}:{vrid}"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    env = SimpleNamespace(concurrency_lease_seconds=30.0, record_lease_wait_seconds=5.0)
    monkeypatch.setattr(leases_mod, "messaging_env", env)
    monkeypatch.setattr(vrid_guard, "messaging_env", env)
    monkeypatch.setattr(vectorstore, "messaging_env", env)
    monkeypatch.setattr(leases_mod, "_POLL_S", 0.01)
    monkeypatch.setattr(leases_mod, "_MIN_RENEW_S", 0.05)
    return env


@pytest.fixture
def fake(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> OwnedLeases:
    fake = OwnedLeases()
    leases = RecordLeases()
    leases.bind(fake)
    monkeypatch.setattr(VectorStore, "vrid_leases", leases)
    return fake


async def test_single_guard_uses_vrid_key_and_releases(fake: OwnedLeases) -> None:
    async with guard_virtual_record("dedup:rec-1", ORG, "v1") as handle:
        assert handle is not None
        assert list(fake.owner) == [_key("v1")] and fake.owner[_key("v1")].startswith("dedup:rec-1:")
        assert vectorstore._HELD_LEASE.get() is handle, "a fenced delete under it confirms this lease"
        assert is_guarded(ORG, "v1")
    assert fake.owner == {} and not is_guarded(ORG, "v1")

    with pytest.raises(RuntimeError):
        async with guard_virtual_record("dedup:rec-1", ORG, "v1"):
            raise RuntimeError("attach failed")
    assert fake.owner == {}


async def test_guard_is_reentrant_per_vrid(fake: OwnedLeases) -> None:
    async with guard_virtual_record("delete:a", ORG, "v1"):
        async with guard_virtual_record("rewrite:v1", ORG, "v1") as nested:
            assert nested is None
        async with guard_virtual_records("forget:a", ORG, ["v1"]) as batch:
            assert batch.held == ["v1"] and batch.busy == []
        async with guard_virtual_record("swap-release:v2", ORG, "v2"):
            assert set(fake.owner) == {_key("v1"), _key("v2")}
    assert fake.acquired == [_key("v1"), _key("v2")]


async def test_busy_raises_virtual_record_busy(fake: OwnedLeases) -> None:
    fake.owner[_key("v1")] = "another process"
    entered = False
    with pytest.raises(VirtualRecordBusy):
        async with guard_virtual_record("dedup:rec-1", ORG, "v1", wait_s=0.05):
            entered = True
    assert not entered
    assert fake.owner == {_key("v1"): "another process"}


async def test_nested_guard_never_waits_for_another_virtual_record(fake: OwnedLeases) -> None:
    """Holding one guard and waiting on a second is how two tasks would deadlock: the second is busy at once instead."""
    fake.owner[_key("v2")] = "another process"
    loop = asyncio.get_running_loop()
    async with guard_virtual_record("delete:a", ORG, "v1"):
        started = loop.time()
        with pytest.raises(VirtualRecordBusy):
            async with guard_virtual_record("delete:a", ORG, "v2"):
                pytest.fail("entered without the lease")
        # wall-clock-ok: a wait for the other lease would take its full wait; busy at once is milliseconds
        assert loop.time() - started < 1.0


async def test_redis_error_propagates_and_nothing_runs(fake: OwnedLeases) -> None:
    fake.acquire_error = ConnectionError("lease store unreachable")
    with pytest.raises(ConnectionError):
        async with guard_virtual_record("delete:a", ORG, "v1"):
            pytest.fail("deleted without the guard")
    with pytest.raises(ConnectionError):
        async with guard_virtual_records("delete:a", ORG, ["v1", "v2"]):
            pytest.fail("deleted without the guard")


async def test_a_lease_lost_while_the_body_runs_stops_it(fake: OwnedLeases, env: SimpleNamespace) -> None:
    env.concurrency_lease_seconds = 0.15
    fake.renews = False
    ran_on = False
    with pytest.raises(VirtualRecordBusy):
        async with guard_virtual_record("delete:a", ORG, "v1"):
            await asyncio.sleep(1.0)
            ran_on = True
    assert not ran_on


async def test_batch_try_acquire_splits_held_and_busy(fake: OwnedLeases, env: SimpleNamespace) -> None:
    env.concurrency_lease_seconds = 0.15
    fake.owner[_key("v2")] = "another process"
    loop = asyncio.get_running_loop()
    started = loop.time()
    async with guard_virtual_records("delete:a", ORG, ["v1", "v2", "v3", "v1"]) as batch:
        # wall-clock-ok: waiting for the held one would take the lease wait; not waiting is milliseconds
        assert loop.time() - started < 1.0, "a held one is not waited for"
        assert batch.held == ["v1", "v3"] and batch.busy == ["v2"]
        assert is_guarded(ORG, "v1") and is_guarded(ORG, "v3") and not is_guarded(ORG, "v2")
        await asyncio.sleep(0.2)
    renewed = [sorted(pool for pool, _ in call) for call in fake.renew_many_calls]
    assert renewed and all(call == [_key("v1"), _key("v3")] for call in renewed), "one renewer for the whole batch"
    assert fake.owner == {_key("v2"): "another process"}


async def test_batch_confirm_drops_lost(fake: OwnedLeases) -> None:
    async with guard_virtual_records("delete:a", ORG, ["v1", "v3"]) as batch:
        fake.owner[_key("v1")] = "a newer run"
        assert await batch.confirm() == ["v3"]
        assert batch.held == ["v3"]
        assert await batch.confirm() == ["v3"]
    assert fake.owner == {_key("v1"): "a newer run"}


async def test_unbound_falls_back_to_local_lock_and_warns_once(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(VectorStore, "vrid_leases", None)
    monkeypatch.setattr(vrid_guard, "_warned_local", False)
    inside, overlap = {"n": 0}, {"max": 0}

    async def holder() -> None:
        async with guard_virtual_record("delete:a", ORG, "v1"):
            inside["n"] += 1
            overlap["max"] = max(overlap["max"], inside["n"])
            await asyncio.sleep(0.05)
            inside["n"] -= 1

    with caplog.at_level(logging.WARNING, logger=vrid_guard.__name__):
        await asyncio.gather(holder(), holder(), holder())
        async with guard_virtual_record("dedup:a", ORG, "v1"):
            async with guard_virtual_records("delete:b", ORG, ["v1", "v2"]) as batch:
                assert batch.held == ["v1", "v2"] and batch.busy == []
    assert overlap["max"] == 1
    assert sum("process-local" in r.getMessage() for r in caplog.records) == 1


async def test_unbound_batch_reports_a_locally_held_one_as_busy(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(VectorStore, "vrid_leases", None)
    held, release = asyncio.Event(), asyncio.Event()

    async def other_task() -> None:
        async with guard_virtual_record("dedup:a", ORG, "v1"):
            held.set()
            await release.wait()

    task = asyncio.ensure_future(other_task())
    await held.wait()
    async with guard_virtual_records("delete:b", ORG, ["v1", "v2"]) as batch:
        assert batch.held == ["v2"] and batch.busy == ["v1"]
    release.set()
    await task


async def test_hold_virtual_record_skips_under_guard(fake: OwnedLeases) -> None:
    async with guard_virtual_record("dedup:rec-1", ORG, "v1"):
        async with hold_virtual_record("apply:rec-1", ORG, "v1"):
            pass
    async with guard_virtual_records("delete:a", ORG, ["v2"]):
        async with hold_virtual_record("apply:rec-2", ORG, "v2"):
            pass
    assert fake.acquired == [_key("v1"), _key("v2")]


async def test_a_guard_without_an_org_refuses_to_run(fake: OwnedLeases) -> None:
    with pytest.raises(ValueError):
        async with guard_virtual_record("delete:a", "", "v1"):
            pytest.fail("guarded nothing")
    async with guard_virtual_record("delete:a", ORG, None) as handle:
        assert handle is None
    assert fake.acquired == []
