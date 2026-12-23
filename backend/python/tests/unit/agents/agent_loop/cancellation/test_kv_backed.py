"""`KVBackedRunCancellationRegistry` (`app/agents/agent_loop/cancellation/
kv_backed.py`) — cross-process cancellation fan-out over a `KeyValueStore`,
for a multi-worker/multi-replica query service where a cancel POST can land
on a process that doesn't own the run. Uses a real in-memory fake store
(no Redis/etcd) and a shrunk poll interval so the watcher tests run fast."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from app.agent_loop_lib.core.context import CancellationToken
from app.agents.agent_loop.cancellation import kv_backed as kv_backed_module
from app.agents.agent_loop.cancellation.kv_backed import (
    KVBackedRunCancellationRegistry,
    allow_runs_of_user,
    stop_runs_of_user,
)
from app.agents.agent_loop.cancellation.registry import RunOwner
from app.utils import logging_fields
from tests.support.eventually import until
from tests.support.settle import settle


def _owner(
    user_id: str = "user-1", org_id: str = "org-1", conversation_id: str | None = "conv-1"
) -> RunOwner:
    return RunOwner(user_id=user_id, org_id=org_id, conversation_id=conversation_id)


class _FakeKVStore:
    """Minimal in-memory stand-in for `KeyValueStore[str]` — only the three
    methods `KVBackedRunCancellationRegistry` actually calls."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def create_key(
        self, key: str, value: str, overwrite: bool = True, ttl: int | None = None,
    ) -> bool:
        if not overwrite and key in self.data:
            return False
        self.data[key] = value
        return True

    async def get_key(self, key: str) -> str | None:
        return self.data.get(key)

    async def delete_key(self, key: str) -> bool:
        return self.data.pop(key, None) is not None


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real 2s poll interval would make the watcher tests below slow
    (or flaky under load); every test in this module gets a fast one."""
    monkeypatch.setattr(kv_backed_module, "_POLL_INTERVAL_SECONDS", 0.01)


class _FlakyLiveMarkerStore(_FakeKVStore):
    """Refuses live-marker writes while `down`; everything else works."""

    def __init__(self) -> None:
        super().__init__()
        self.down = False
        self.failed_marks = 0

    async def create_key(
        self, key: str, value: str, overwrite: bool = True, ttl: int | None = None,
    ) -> bool:
        if self.down and key.endswith(kv_backed_module._LIVE_SUFFIX):
            self.failed_marks += 1
            raise ConnectionError("store unreachable")
        return await super().create_key(key, value, overwrite=overwrite, ttl=ttl)


class TestRegister:
    async def test_a_register_cancelled_while_marking_the_run_live_leaves_no_entry(self) -> None:
        """The caller's cleanup only runs once register returns, so a client that disconnects
        during the marker write must not leave a local entry that answers 409 to a later run."""
        store = _FakeKVStore()
        writing = asyncio.Event()

        async def _hanging(*_args: object, **_kwargs: object) -> bool:
            writing.set()
            await asyncio.Event().wait()
            return True

        store.create_key = _hanging  # type: ignore[method-assign]
        registry = KVBackedRunCancellationRegistry(store)
        task = asyncio.ensure_future(registry.register("run-1", CancellationToken(), _owner()))
        await writing.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert await registry.is_active("run-1") is False
        assert registry._watchers == {}


class TestLocalHit:
    """Same worker owns the run — no KV round trip, same outcomes as
    `InProcessRunCancellationRegistry` alone."""

    async def test_is_active_reflects_the_local_entry(self) -> None:
        registry = KVBackedRunCancellationRegistry(_FakeKVStore())
        assert await registry.is_active("run-1") is False
        await registry.register("run-1", CancellationToken(), _owner())
        assert await registry.is_active("run-1") is True
        await registry.unregister("run-1")

    async def test_matching_owner_cancels_locally_without_touching_the_store(self) -> None:
        store = _FakeKVStore()
        registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        await registry.register("run-1", token, _owner())

        outcome = await registry.cancel("run-1", _owner())

        assert outcome == "cancelled"
        assert token.is_cancelled is True
        assert kv_backed_module._key("run-1") not in store.data
        await registry.unregister("run-1")

    async def test_mismatched_owner_is_forbidden_locally_without_touching_the_store(self) -> None:
        store = _FakeKVStore()
        registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        await registry.register("run-1", token, _owner(user_id="alice"))

        outcome = await registry.cancel("run-1", _owner(user_id="mallory"))

        assert outcome == "forbidden"
        assert token.is_cancelled is False
        assert kv_backed_module._key("run-1") not in store.data
        await registry.unregister("run-1")

    async def test_mismatched_conversation_id_is_forbidden_locally_for_the_same_user_and_org(
        self,
    ) -> None:
        """Same same-user, cross-conversation guard as InProcess, exercised
        through the KV-backed wrapper's local-hit path."""
        store = _FakeKVStore()
        registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        await registry.register("run-1", token, _owner(conversation_id="conv-B"))

        outcome = await registry.cancel("run-1", _owner(conversation_id="conv-A"))

        assert outcome == "forbidden"
        assert token.is_cancelled is False
        assert kv_backed_module._key("run-1") not in store.data
        await registry.unregister("run-1")


class TestCrossProcessCancel:
    """A cancel POST lands on a worker that doesn't own the run — it must
    publish to the store, and only the OWNING worker's watcher, polling
    the same store, actually flips the token."""

    async def test_owning_workers_watcher_picks_up_a_cross_process_cancel(self) -> None:
        store = _FakeKVStore()
        owner_registry = KVBackedRunCancellationRegistry(store)
        other_registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        await owner_registry.register("run-1", token, _owner())
        try:
            outcome = await other_registry.cancel("run-1", _owner())
            # "Delivered", not "confirmed" yet — the watcher hasn't polled.
            assert outcome == "cancelled"
            assert token.is_cancelled is False

            await asyncio.wait_for(token.wait(), timeout=2.0)
            assert token.is_cancelled is True
        finally:
            await owner_registry.unregister("run-1")

    async def test_a_cross_process_cancel_stops_a_running_sandbox_call(self) -> None:
        from app.agent_loop_lib.sandbox.manager import (
            SandboxCallStopped,
            SandboxManager,
        )

        store = _FakeKVStore()
        owner_registry = KVBackedRunCancellationRegistry(store)
        other_registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        await owner_registry.register("run-1", token, _owner())
        manager = SandboxManager(stop_token=token)
        running = asyncio.Event()

        async def sandbox_call() -> str:
            running.set()
            await asyncio.sleep(60)
            return "ran"

        try:
            call = asyncio.ensure_future(manager.unless_stopped(sandbox_call, tool="run_code"))
            await running.wait()
            assert await other_registry.cancel("run-1", _owner()) == "cancelled"
            with pytest.raises(SandboxCallStopped):
                await settle(call)
        finally:
            await owner_registry.unregister("run-1")

    async def test_watcher_rejects_a_mismatched_requester_then_accepts_the_real_one(self) -> None:
        store = _FakeKVStore()
        owner_registry = KVBackedRunCancellationRegistry(store)
        other_registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        await owner_registry.register("run-1", token, _owner())
        try:
            wrong_outcome = await other_registry.cancel("run-1", _owner(user_id="mallory"))
            assert wrong_outcome == "cancelled"  # delivered — watcher decides

            # Give the watcher a few poll ticks to see (and reject) it.
            await asyncio.sleep(0.05)
            assert token.is_cancelled is False

            real_outcome = await other_registry.cancel("run-1", _owner())
            assert real_outcome == "cancelled"

            await asyncio.wait_for(token.wait(), timeout=2.0)
            assert token.is_cancelled is True
        finally:
            await owner_registry.unregister("run-1")

    async def test_watcher_rejects_a_cross_process_conversation_id_mismatch(self) -> None:
        """`conversation_id` must survive the `model_dump_json()`/
        `model_validate_json()` round trip through the KV store and still
        be enforced by the owning worker's watcher, not just the local
        (same-process) `cancel()` path covered by TestLocalHit above."""
        store = _FakeKVStore()
        owner_registry = KVBackedRunCancellationRegistry(store)
        other_registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        await owner_registry.register("run-1", token, _owner(conversation_id="conv-B"))
        try:
            outcome = await other_registry.cancel("run-1", _owner(conversation_id="conv-A"))
            assert outcome == "cancelled"  # delivered — watcher decides

            await asyncio.sleep(0.05)
            assert token.is_cancelled is False
        finally:
            await owner_registry.unregister("run-1")

    async def test_store_publish_failure_on_a_cross_process_miss_returns_not_found(self) -> None:
        store = _FakeKVStore()

        async def _boom(*_args: object, **_kwargs: object) -> bool:
            raise RuntimeError("redis unreachable")

        store.data[kv_backed_module._live_key("no-such-run")] = "live"
        store.create_key = _boom  # type: ignore[method-assign]
        registry = KVBackedRunCancellationRegistry(store)

        outcome = await registry.cancel("no-such-run", _owner())

        assert outcome == "not_found"

    async def test_cancel_for_a_run_id_nobody_owns_anywhere_is_not_found(self) -> None:
        """No worker registered the run, so no worker marked it live: the caller hears that
        no run was cancelled. The cancel is still published, inert, for an owner that writes no marker."""
        store = _FakeKVStore()
        registry = KVBackedRunCancellationRegistry(store)

        outcome = await registry.cancel("orphan-run", _owner())

        assert outcome == "not_found"
        assert list(store.data) == [kv_backed_module._key("orphan-run")]

    async def test_a_run_on_a_worker_that_writes_no_marker_is_still_cancelled(self) -> None:
        """During a rolling upgrade the owner may be an older worker that never marks its runs live."""
        store = _FakeKVStore()
        owner_registry = KVBackedRunCancellationRegistry(store)
        other_registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        await owner_registry.register("run-1", token, _owner())
        del store.data[kv_backed_module._live_key("run-1")]
        try:
            assert await other_registry.cancel("run-1", _owner()) == "not_found"

            await asyncio.wait_for(token.wait(), timeout=2.0)
        finally:
            await owner_registry.unregister("run-1")

    async def test_a_marker_whose_first_write_failed_is_written_once_the_store_recovers(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Retried on the next poll tick, not at the next renewal minutes later."""
        monkeypatch.setattr(kv_backed_module, "_LIVE_RENEW_SECONDS", 3600.0)
        store = _FlakyLiveMarkerStore()
        owner_registry = KVBackedRunCancellationRegistry(store)
        other_registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        store.down = True
        await owner_registry.register("run-1", token, _owner())
        try:
            assert kv_backed_module._live_key("run-1") not in store.data
            assert await until(lambda: store.failed_marks >= 2)

            store.down = False
            assert await until(lambda: kv_backed_module._live_key("run-1") in store.data)
            assert await other_registry.cancel("run-1", _owner()) == "cancelled"
            await asyncio.wait_for(token.wait(), timeout=2.0)
        finally:
            await owner_registry.unregister("run-1")

    async def test_a_marker_that_expired_while_renewals_failed_is_written_again(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(kv_backed_module, "_LIVE_RENEW_SECONDS", 0.0)
        store = _FlakyLiveMarkerStore()
        owner_registry = KVBackedRunCancellationRegistry(store)
        await owner_registry.register("run-1", CancellationToken(), _owner())
        try:
            store.down = True
            del store.data[kv_backed_module._live_key("run-1")]  # its TTL ran out
            assert await until(lambda: store.failed_marks >= 2)

            store.down = False
            assert await until(lambda: kv_backed_module._live_key("run-1") in store.data)
        finally:
            await owner_registry.unregister("run-1")

    async def test_a_live_marker_that_cannot_be_read_still_publishes(self) -> None:
        """An unreadable store must not turn a live run's stop into "nothing to cancel"."""
        store = _FakeKVStore()
        store.get_key = AsyncMock(side_effect=ConnectionError("etcd down"))  # type: ignore[method-assign]
        registry = KVBackedRunCancellationRegistry(store)

        outcome = await registry.cancel("run-1", _owner())

        assert outcome == "cancelled"
        assert store.data[kv_backed_module._key("run-1")]

    async def test_a_run_stays_marked_live_past_the_marker_ttl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A run longer than the marker's TTL is still found: its watcher renews the marker."""
        monkeypatch.setattr(kv_backed_module, "_LIVE_RENEW_SECONDS", 0.0)
        store = _FakeKVStore()
        owner_registry = KVBackedRunCancellationRegistry(store)
        writes: list[str] = []
        real_create = store.create_key

        async def _recording(key: str, value: str, overwrite: bool = True, ttl: int | None = None) -> bool:
            writes.append(key)
            return await real_create(key, value, overwrite=overwrite, ttl=ttl)

        store.create_key = _recording  # type: ignore[method-assign]
        await owner_registry.register("run-1", CancellationToken(), _owner())
        try:
            assert await until(lambda: writes.count(kv_backed_module._live_key("run-1")) > 1)
        finally:
            await owner_registry.unregister("run-1")


class TestStopOfAPerson:
    async def test_every_run_of_the_person_stops_and_nobody_elses(self) -> None:
        store = _FakeKVStore()
        registry = KVBackedRunCancellationRegistry(store)
        owners = {
            "run-1": _owner(), "run-2": _owner(conversation_id="conv-2"),
            "other-person": _owner(user_id="user-2"), "other-org": _owner(org_id="org-2"),
        }
        tokens = {run: CancellationToken() for run in owners}
        for run, owner in owners.items():
            await registry.register(run, tokens[run], owner)
        try:
            await stop_runs_of_user(store, "org-1", "user-1")
            for run in ("run-1", "run-2"):
                await asyncio.wait_for(tokens[run].wait(), timeout=2.0)
            await asyncio.sleep(0.05)
            assert not tokens["other-person"].is_cancelled and not tokens["other-org"].is_cancelled
        finally:
            for run in owners:
                await registry.unregister(run)

    async def test_a_run_started_after_the_stop_was_taken_back_goes_on(self) -> None:
        store = _FakeKVStore()
        registry = KVBackedRunCancellationRegistry(store)
        await stop_runs_of_user(store, "org-1", "user-1")
        await allow_runs_of_user(store, "org-1", "user-1")
        token = CancellationToken()
        await registry.register("run-1", token, _owner())
        try:
            await asyncio.sleep(0.05)
            assert not token.is_cancelled
        finally:
            await registry.unregister("run-1")


class _BatchingKVStore(_FakeKVStore):
    """Counts single-key and many-key reads."""

    def __init__(self) -> None:
        super().__init__()
        self.single_reads = 0
        self.batch_sizes: list[int] = []

    async def get_key(self, key: str) -> str | None:
        self.single_reads += 1
        return await super().get_key(key)

    async def get_keys(self, keys: list[str]) -> dict[str, str | None]:
        self.batch_sizes.append(len(keys))
        return {key: self.data.get(key) for key in keys}


class TestBatchedPolls:
    async def test_the_runs_of_one_process_are_polled_with_one_read_a_tick(self) -> None:
        store = _BatchingKVStore()
        registry = KVBackedRunCancellationRegistry(store)
        tokens = {run: CancellationToken() for run in ("run-1", "run-2", "run-3")}
        for run, token in tokens.items():
            await registry.register(run, token, _owner())
        try:
            assert await until(lambda: len(store.batch_sizes) >= 3)
            assert store.single_reads == 0
            # one key per run and one for the person they all belong to
            assert max(store.batch_sizes) == 4

            assert await KVBackedRunCancellationRegistry(store).cancel("run-2", _owner()) == "cancelled"
            await asyncio.wait_for(tokens["run-2"].wait(), timeout=2.0)
            assert not tokens["run-1"].is_cancelled and not tokens["run-3"].is_cancelled
        finally:
            for run in tokens:
                await registry.unregister(run)

    async def test_a_failed_batch_read_reaches_every_watcher_and_they_keep_polling(self) -> None:
        store = _BatchingKVStore()
        registry = KVBackedRunCancellationRegistry(store)
        store.get_keys = AsyncMock(side_effect=ConnectionError("down"))  # type: ignore[method-assign]
        tokens = {run: CancellationToken() for run in ("run-1", "run-2")}
        for run, token in tokens.items():
            await registry.register(run, token, _owner())
        try:
            assert await until(lambda: store.get_keys.await_count >= 3)
            assert all(not task.done() for task in registry._watchers.values())
        finally:
            for run in tokens:
                await registry.unregister(run)


class TestUnregister:
    async def test_stops_the_watcher_task_and_deletes_the_kv_key(self) -> None:
        store = _FakeKVStore()
        registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        await registry.register("run-1", token, _owner())
        watcher = registry._watchers["run-1"]
        # Simulate a leaked key (e.g. a stray publish) that unregister must
        # still clean up.
        await store.create_key(kv_backed_module._key("run-1"), "stale", overwrite=True)

        await registry.unregister("run-1")

        assert watcher.done()
        assert "run-1" not in registry._watchers
        assert await store.get_key(kv_backed_module._key("run-1")) is None
        assert await store.get_key(kv_backed_module._live_key("run-1")) is None

    async def test_a_cancel_published_after_unregister_finds_no_active_watcher(self) -> None:
        store = _FakeKVStore()
        owner_registry = KVBackedRunCancellationRegistry(store)
        other_registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        await owner_registry.register("run-1", token, _owner())
        await owner_registry.unregister("run-1")

        outcome = await other_registry.cancel("run-1", _owner())

        # unregister() removed the run's live marker, so a finished run is not "cancelled".
        assert outcome == "not_found"
        assert kv_backed_module._live_key("run-1") not in store.data
        await asyncio.sleep(0.05)
        assert token.is_cancelled is False


class TestPollFailures:
    """The store raises a failed read without logging it, so the poll is the
    only layer that can report an unreachable store."""

    @pytest.fixture(autouse=True)
    def _fresh_log_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(logging_fields, "_log_once_last", {})

    @staticmethod
    async def _poll_failing(registry: KVBackedRunCancellationRegistry, run_id: str, ticks: int) -> None:
        await registry.register(run_id, CancellationToken(), _owner())
        await asyncio.sleep(kv_backed_module._POLL_INTERVAL_SECONDS * ticks)
        await registry.unregister(run_id)

    async def test_a_failing_poll_warns_once_then_stays_at_debug(self, caplog: pytest.LogCaptureFixture) -> None:
        store = _FakeKVStore()
        store.get_key = AsyncMock(side_effect=ConnectionError("Failed to get key: etcd down"))
        registry = KVBackedRunCancellationRegistry(store)
        caplog.set_level(logging.DEBUG, logger=kv_backed_module.__name__)

        await self._poll_failing(registry, "run-1", ticks=10)
        await self._poll_failing(registry, "run-2", ticks=10)

        polls = [r for r in caplog.records if "poll failed" in r.getMessage()]
        assert store.get_key.await_count >= 4
        assert [r.levelno for r in polls if r.levelno >= logging.WARNING] == [logging.WARNING]
        assert polls[0].levelno == logging.WARNING
        assert polls[0].exc_info is not None
        assert all(r.levelno == logging.DEBUG for r in polls[1:])

    async def test_a_poll_failing_again_after_the_interval_warns_again(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = _FakeKVStore()
        store.get_key = AsyncMock(side_effect=ConnectionError("Failed to get key: etcd down"))
        registry = KVBackedRunCancellationRegistry(store)
        caplog.set_level(logging.DEBUG, logger=kv_backed_module.__name__)

        await self._poll_failing(registry, "run-1", ticks=5)
        for key in logging_fields._log_once_last:
            logging_fields._log_once_last[key] -= kv_backed_module._POLL_WARNING_INTERVAL_SECONDS + 1
        await self._poll_failing(registry, "run-1", ticks=5)

        warnings = [r for r in caplog.records if "poll failed" in r.getMessage() and r.levelno >= logging.WARNING]
        assert len(warnings) == 2


class TestLegacyCancelPayload:
    async def test_legacy_payload_from_another_user_is_refused_by_the_watcher(self) -> None:
        store = _FakeKVStore()
        owner_registry = KVBackedRunCancellationRegistry(store)
        token = CancellationToken()
        await owner_registry.register("run-1", token, _owner(user_id="user-a"))
        try:
            legacy = RunOwner(user_id="user-b", org_id="org-1", conversation_id="conv-1")
            from app.agents.agent_loop.cancellation.kv_backed import _key

            await store.create_key(_key("run-1"), legacy.model_dump_json())
            await asyncio.sleep(0.1)
            assert token.is_cancelled is False
        finally:
            await owner_registry.unregister("run-1")
