"""The janitor runner: schedule, lease, settings, budgets, cursor saves, failures and dry-run."""

from __future__ import annotations

import asyncio
import copy
import logging
from typing import Any, Never
from unittest.mock import MagicMock

import pytest

from app.core import org_context
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from app.services.janitor import runner as runner_module
from app.services.janitor.lease import NullLock
from app.services.janitor.runner import JanitorRunner, Outcome
from app.services.janitor.settings import (
    COUNT_KEYS,
    DATA_RETENTION_DEFAULTS,
    RetentionSettings,
    override_env_name,
)
from app.services.janitor.state import state_key
from app.services.janitor.task import BatchResult, JanitorContext
from app.utils.log_redaction import redact_secrets_in_text
from tests.support.config_double import bridge_cas_class
from tests.support.log_capture import assert_text_free, logged_line
from tests.support.platform_event_capture import replace_event_listener

NOW_S = 1_800_000_000.0


@bridge_cas_class  # the code writes with update_config; the fake keeps what it saved
class _Config:
    def __init__(self, values: dict[str, Any] | None = None) -> None:
        self.values: dict[str, Any] = dict(values or {})
        self.saves: list[tuple[str, dict]] = []
        self.fail_reads: set[str] = set()

    async def get_config(self, key, default=None, use_cache=False, *, raise_on_error=False, **_) -> object:
        if key in self.fail_reads:
            raise RuntimeError(f"cannot read {key}")
        return copy.deepcopy(self.values.get(key, default))

    async def set_config(self, key, value, **_) -> bool:
        self.values[key] = copy.deepcopy(value)
        self.saves.append((key, copy.deepcopy(value)))
        return True


class _Lock:
    def __init__(self, acquire: bool = True, refreshes: list[bool] | None = None) -> None:
        self.acquire = acquire
        self.refreshes = list(refreshes or [])
        self.calls: list[str] = []

    async def try_acquire(self) -> bool:
        self.calls.append("acquire")
        return self.acquire

    async def refresh(self) -> bool:
        self.calls.append("refresh")
        return self.refreshes.pop(0) if self.refreshes else True

    async def release(self) -> None:
        self.calls.append("release")

    async def close(self) -> None:
        self.calls.append("close")


class _Task:
    name = "fakeTask"
    interval_seconds = 3600.0
    leased = True
    default_enabled = True
    default_dry_run = False
    setting_keys = ("userActivitiesDays",)

    def __init__(self, results: list[BatchResult | Exception] | None = None) -> None:
        self.results = list(results or [BatchResult(processed=1)])
        self.contexts: list[JanitorContext] = []
        self.bound: list[org_context.OrgContext | None] = []

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        self.contexts.append(ctx)
        self.bound.append(org_context.peek())
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class _Clock:
    def __init__(self) -> None:
        self.now = NOW_S

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def metrics(monkeypatch) -> dict[str, list]:
    seen: dict[str, list] = {"runs": [], "items": []}
    replace_event_listener(
        monkeypatch, "janitor.task.ran", lambda task, outcome: seen["runs"].append((task, outcome)), "task", "outcome",
    )
    replace_event_listener(
        monkeypatch, "janitor.items.processed", lambda task, result, n, dry_run: seen["items"].append((task, result, n, dry_run)),
        "task", "result", "count", "dry_run",
    )
    return seen


@pytest.fixture
def lock(monkeypatch) -> _Lock:
    lock = _Lock()
    monkeypatch.setattr(runner_module, "janitor_lock", lambda logger, redis_config, task, owner: lock)
    return lock


def _runner(task, *, settings: dict | None = None, raw: _Config | None = None, clock: _Clock | None = None, **kw) -> JanitorRunner:
    settings_config = _Config({PLATFORM_SETTINGS_KEY: {"dataRetention": settings or {}}})

    async def _settings() -> _Config:
        return settings_config

    async def _redis() -> dict:
        return {}

    return JanitorRunner(
        app_container=MagicMock(), graph_provider=None, tasks=[task], settings_config=_settings,
        raw_config=raw or _Config(), redis_config=_redis, logger=MagicMock(), clock=clock or _Clock(), **kw,
    )


async def test_finishes_and_saves_state(lock, metrics) -> None:
    task = _Task([BatchResult(processed=2, deleted=1, cursor={"after": "a"})])
    raw = _Config()
    assert await _runner(task, raw=raw).tick(task) == Outcome.FINISHED
    state = raw.values[state_key("fakeTask")]
    assert state["lastOutcome"] == "finished" and state["cursor"] == {"after": "a"}
    assert state["lastCounts"] == {"processed": 2, "deleted": 1, "skipped": 0, "failed": 0}
    assert state["lastRunAt"] == int(NOW_S * 1000) and state["lastFinishedAt"] == int(NOW_S * 1000)
    assert lock.calls == ["acquire", "release"]
    assert metrics["runs"] == [("fakeTask", "finished")]
    assert task.bound[0].kind == "system" and task.bound[0].source == "system:janitor.fakeTask"


async def test_not_due_skips_without_lease(lock, metrics) -> None:
    raw = _Config({state_key("fakeTask"): {"lastRunAt": int(NOW_S * 1000) - 1000, "lastOutcome": "finished"}})
    task = _Task()
    assert await _runner(task, raw=raw).tick(task) == Outcome.NOT_DUE
    assert lock.calls == [] and task.contexts == [] and raw.saves == []


async def test_interval_env_override(lock, metrics, monkeypatch) -> None:
    monkeypatch.setenv("JANITOR_FAKE_TASK_INTERVAL_SECONDS", "1")
    raw = _Config({state_key("fakeTask"): {"lastRunAt": int(NOW_S * 1000) - 1000, "lastOutcome": "finished"}})
    task = _Task()
    assert await _runner(task, raw=raw).tick(task) == Outcome.FINISHED


async def test_not_leader(lock, metrics) -> None:
    lock.acquire = False
    task = _Task()
    raw = _Config()
    assert await _runner(task, raw=raw).tick(task) == Outcome.NOT_LEADER
    assert task.contexts == [] and raw.saves == [] and "release" not in lock.calls
    assert metrics["runs"] == [("fakeTask", "not_leader")]


async def test_disabled_task_records_outcome(lock, metrics) -> None:
    task = _Task()
    raw = _Config()
    outcome = await _runner(task, raw=raw, settings={"tasks": {"fakeTask": {"enabled": False}}}).tick(task)
    assert outcome == Outcome.DISABLED and task.contexts == []
    state = raw.values[state_key("fakeTask")]
    assert state["lastOutcome"] == "disabled" and state["enabled"] is False
    assert lock.calls == ["acquire", "release"]


async def test_saves_cursor_after_each_batch(lock, metrics) -> None:
    task = _Task([
        BatchResult(processed=1, more=True, cursor={"page": 1}),
        BatchResult(processed=1, more=True, cursor={"page": 2}),
        BatchResult(processed=1, more=False, cursor={"page": 3}),
    ])
    raw = _Config()
    assert await _runner(task, raw=raw).tick(task) == Outcome.FINISHED
    assert [value["cursor"] for _, value in raw.saves] == [{"page": 1}, {"page": 2}, {"page": 3}]
    assert [ctx.cursor for ctx in task.contexts] == [{}, {"page": 1}, {"page": 2}]
    assert raw.saves[-1][1]["lastCounts"]["processed"] == 3


async def test_cursor_resumes_from_saved_state(lock, metrics) -> None:
    raw = _Config({state_key("fakeTask"): {"cursor": {"page": 7}, "lastOutcome": "paused", "lastRunAt": int(NOW_S * 1000),
                                           "lastCounts": {"processed": 4}}})
    task = _Task([BatchResult(processed=1, cursor={"page": 8})])
    assert await _runner(task, raw=raw).tick(task) == Outcome.FINISHED
    assert task.contexts[0].cursor == {"page": 7}
    assert raw.values[state_key("fakeTask")]["lastCounts"]["processed"] == 5


async def test_lost_lease_stops_before_next_batch(lock, metrics) -> None:
    lock.refreshes = [False]
    task = _Task([BatchResult(more=True, cursor={"page": 1}), BatchResult(cursor={"page": 2})])
    raw = _Config()
    assert await _runner(task, raw=raw).tick(task) == Outcome.LOST_LEASE
    assert len(task.contexts) == 1
    assert [value["cursor"] for _, value in raw.saves] == [{"page": 1}]
    assert lock.calls == ["acquire", "refresh", "release"]


async def test_a_run_cut_short_resumes_on_the_next_tick(lock, metrics) -> None:
    lock.refreshes = [False]
    task = _Task([BatchResult(more=True, cursor={"page": 1}), BatchResult(cursor={"page": 2})])
    raw = _Config()
    runner = _runner(task, raw=raw)
    assert await runner.tick(task) == Outcome.LOST_LEASE
    assert raw.values[state_key("fakeTask")]["lastOutcome"] == "running"
    # Within the interval, but the saved run never ended: it carries on from its cursor.
    assert await runner.tick(task) == Outcome.FINISHED
    assert task.contexts[1].cursor == {"page": 1}


async def test_budget_pauses(lock, metrics) -> None:
    task = _Task([BatchResult(more=True, cursor={"page": i}) for i in range(1, 5)])
    raw = _Config()
    runner = _runner(task, raw=raw, max_batches_per_tick=2)
    assert await runner.tick(task) == Outcome.PAUSED
    state = raw.values[state_key("fakeTask")]
    assert state["lastOutcome"] == "paused" and state["cursor"] == {"page": 2}
    assert len(task.contexts) == 2
    # Paused means due on the next tick, whatever the interval.
    assert await runner.tick(task) == Outcome.PAUSED
    assert task.contexts[2].cursor == {"page": 2}


async def test_deadline_pauses(lock, metrics) -> None:
    clock = _Clock()

    class _Slow(_Task):
        async def run_batch(self, ctx) -> BatchResult:
            clock.now += 200
            return await super().run_batch(ctx)

    task = _Slow([BatchResult(more=True), BatchResult(more=True), BatchResult(more=True)])
    assert await _runner(task, clock=clock, max_tick_seconds=300).tick(task) == Outcome.PAUSED
    assert len(task.contexts) == 2


async def test_batch_failure_increments_and_backs_off(lock, metrics) -> None:
    task = _Task([BatchResult(more=True, cursor={"page": 1}), RuntimeError("boom")])
    raw = _Config()
    clock = _Clock()
    runner = _runner(task, raw=raw, clock=clock)
    assert await runner.tick(task) == Outcome.FAILED
    state = raw.values[state_key("fakeTask")]
    assert state["consecutiveFailures"] == 1 and state["lastOutcome"] == "failed"
    assert state["cursor"] == {"page": 1}
    assert state["nextAt"] == int(NOW_S * 1000) + 120_000
    assert await runner.tick(task) == Outcome.NOT_DUE
    clock.now += 120
    task.results = [RuntimeError("again")]
    assert await runner.tick(task) == Outcome.FAILED
    state = raw.values[state_key("fakeTask")]
    assert state["consecutiveFailures"] == 2 and state["nextAt"] == int(clock.now * 1000) + 240_000
    clock.now += 240
    task.results = [BatchResult()]
    assert await runner.tick(task) == Outcome.FINISHED
    state = raw.values[state_key("fakeTask")]
    assert state["consecutiveFailures"] == 0 and state["nextAt"] is None
    assert lock.calls.count("release") == 3


async def test_backoff_is_capped_by_the_interval(lock, metrics) -> None:
    task = _Task([RuntimeError("boom")])
    task.interval_seconds = 30.0
    raw = _Config({state_key("fakeTask"): {"consecutiveFailures": 5, "lastOutcome": "failed"}})
    await _runner(task, raw=raw).tick(task)
    assert raw.values[state_key("fakeTask")]["nextAt"] == int(NOW_S * 1000) + 30_000


async def test_batch_timeout_is_a_failure(lock, metrics) -> None:
    class _Hangs(_Task):
        async def run_batch(self, ctx) -> None:
            await asyncio.sleep(10)

    task = _Hangs()
    raw = _Config()
    assert await _runner(task, raw=raw, max_tick_seconds=0.01).tick(task) == Outcome.FAILED
    assert raw.values[state_key("fakeTask")]["consecutiveFailures"] == 1


@pytest.mark.parametrize(("failure", "error_class", "level"), [
    (TimeoutError(), "timeout", logging.WARNING),  # an outage: it resumes from its cursor next tick
    (RuntimeError("boom"), "internal", logging.ERROR),
])
async def test_a_failed_batch_is_logged_at_its_class(lock, metrics, caplog, failure, error_class, level) -> None:
    task = _Task([failure])
    runner = _runner(task)
    runner.logger = logging.getLogger("janitor-test")
    with caplog.at_level(logging.WARNING, logger="janitor-test"):
        assert await runner.tick(task) == Outcome.FAILED
    (line,) = [r for r in caplog.records if r.getMessage() == "janitor.batch_failed"]
    assert (line.levelno, line.error_class, line.janitor_task) == (level, error_class, "fakeTask")
    assert_text_free(caplog.records, "boom")


async def test_settings_unreadable_runs_nothing(lock, metrics) -> None:
    task = _Task()
    raw = _Config()
    runner = _runner(task, raw=raw)
    broken = _Config()
    broken.fail_reads.add(PLATFORM_SETTINGS_KEY)

    async def _settings() -> _Config:
        return broken

    runner.settings_config = _settings
    assert await runner.tick(task) == Outcome.SETTINGS_UNREADABLE
    assert task.contexts == []
    state = raw.values[state_key("fakeTask")]
    assert state["lastOutcome"] == "settings_unreadable" and state["lastRunAt"] is None
    assert lock.calls == ["acquire", "release"]
    assert metrics["runs"] == [("fakeTask", "settings_unreadable")]


async def test_settings_before_setup_skip_without_an_error(lock, metrics) -> None:
    from app.services.janitor.settings import JanitorNotSetUpError

    task = _Task()
    runner = _runner(task)

    async def _not_set_up() -> _Config:
        raise JanitorNotSetUpError

    runner.settings_config = _not_set_up
    assert await runner.tick(task) == Outcome.SETTINGS_UNREADABLE
    assert task.contexts == []
    runner.logger.error.assert_not_called()
    runner.logger.debug.assert_called()


async def test_a_paused_walk_skipped_on_unreadable_settings_resumes_after_a_short_retry(lock, metrics) -> None:
    """The skip left the walk's start as its last run, so it waited the whole interval (a day) to go on."""
    task = _Task([BatchResult(more=True, cursor={"page": 1}), BatchResult(cursor={"page": 2})])
    task.interval_seconds = 24 * 3600.0
    raw, clock = _Config(), _Clock()
    runner = _runner(task, raw=raw, clock=clock, max_batches_per_tick=1)
    good = runner.settings_config
    broken = _Config()
    broken.fail_reads.add(PLATFORM_SETTINGS_KEY)

    async def _broken() -> _Config:
        return broken

    assert await runner.tick(task) == Outcome.PAUSED
    runner.settings_config = _broken
    clock.now += 1
    assert await runner.tick(task) == Outcome.SETTINGS_UNREADABLE
    runner.settings_config = good
    assert await runner.tick(task) == Outcome.NOT_DUE
    clock.now += runner_module.SETTINGS_RETRY_SECONDS
    assert await runner.tick(task) == Outcome.FINISHED
    assert task.contexts[1].cursor == {"page": 1}


async def test_an_unleased_task_skipped_on_unreadable_settings_runs_after_a_short_retry(lock, metrics) -> None:
    task = _Task([BatchResult(processed=1)])
    task.interval_seconds = 24 * 3600.0
    task.leased = False
    clock = _Clock()
    runner = _runner(task, clock=clock)
    good = runner.settings_config
    broken = _Config()
    broken.fail_reads.add(PLATFORM_SETTINGS_KEY)

    async def _broken() -> _Config:
        return broken

    runner.settings_config = _broken
    assert await runner.tick(task) == Outcome.SETTINGS_UNREADABLE
    runner.settings_config = good
    assert await runner.tick(task) == Outcome.NOT_DUE
    clock.now += runner_module.SETTINGS_RETRY_SECONDS
    assert await runner.tick(task) == Outcome.FINISHED


async def test_settings_scope_failure_runs_nothing(lock, metrics) -> None:
    task = _Task()
    runner = _runner(task)

    async def _no_scope() -> Never:
        raise LookupError("no root org")

    runner.settings_config = _no_scope
    assert await runner.tick(task) == Outcome.SETTINGS_UNREADABLE
    assert task.contexts == []


async def test_dry_run_flag_reaches_task_and_metrics(lock, metrics) -> None:
    task = _Task([BatchResult(processed=3, deleted=2, skipped=1)])
    raw = _Config()
    runner = _runner(task, raw=raw, settings={"tasks": {"fakeTask": {"dryRun": True}}})
    assert await runner.tick(task) == Outcome.FINISHED
    assert task.contexts[0].dry_run is True
    assert raw.values[state_key("fakeTask")]["dryRun"] is True
    assert ("fakeTask", "deleted", 2, True) in metrics["items"]
    assert ("fakeTask", "skipped", 1, True) in metrics["items"]
    logged = [c.args for c in runner.logger.info.call_args_list]
    assert any(args[0] == "janitor %s dry-run: would delete %d (%s)" and args[2] == 2 for args in logged)


async def test_settings_and_attempts_reach_the_task(lock, metrics) -> None:
    raw = _Config({state_key("fakeTask"): {"attempts": {"org:o1": {"n": 5, "first": int(NOW_S * 1000) - 1000}}}})

    class _UsesLedger(_Task):
        async def run_batch(self, ctx) -> BatchResult:
            assert ctx.attempts.blocked("org:o1")
            ctx.attempts.fail("org:o2")
            assert ctx.settings.age_ms("userActivitiesDays") == 200 * 24 * 3600 * 1000
            return await super().run_batch(ctx)

    task = _UsesLedger()
    await _runner(task, raw=raw, settings={"userActivitiesDays": 200}).tick(task)
    assert set(raw.values[state_key("fakeTask")]["attempts"]) == {"org:o1", "org:o2"}


async def test_unleased_task_uses_null_lock(monkeypatch, metrics) -> None:
    def _no_lease(*_args) -> Never:
        raise AssertionError("an unleased task takes no lease")

    monkeypatch.setattr(runner_module, "janitor_lock", _no_lease)
    task = _Task()
    task.leased = False
    runner = _runner(task)
    assert await runner.tick(task) == Outcome.FINISHED
    assert isinstance(runner._locks["fakeTask"], NullLock)


async def test_an_unleased_task_is_due_on_every_host_by_its_own_last_run(metrics) -> None:
    raw = _Config()
    clock = _Clock()
    task_a, task_b = _Task([BatchResult(), BatchResult()]), _Task([BatchResult()])
    task_a.leased = task_b.leased = False
    host_a, host_b = _runner(task_a, raw=raw, clock=clock), _runner(task_b, raw=raw, clock=clock)
    assert await host_a.tick(task_a) == Outcome.FINISHED
    # The shared state says it just ran; the other host still sweeps its own.
    assert await host_b.tick(task_b) == Outcome.FINISHED
    assert await host_a.tick(task_a) == Outcome.NOT_DUE
    clock.now += 3600
    assert await host_a.tick(task_a) == Outcome.FINISHED


async def test_lease_unavailable_is_not_leader(monkeypatch, metrics) -> None:
    task = _Task()
    runner = _runner(task)

    async def _redis_down() -> Never:
        raise ConnectionError("no redis config")

    runner.redis_config = _redis_down
    assert await runner.tick(task) == Outcome.NOT_LEADER
    assert task.contexts == []


async def test_run_forever_waits_grace_then_ticks_and_survives_a_failing_task(lock, metrics, monkeypatch) -> None:
    monkeypatch.setenv("JANITOR_STARTUP_GRACE_SECONDS", "5")
    monkeypatch.setenv("JANITOR_TICK_SECONDS", "7")
    sleeps: list[float] = []

    async def _sleep(seconds) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    bad = _Task()
    bad.name = "badTask"
    good = _Task()
    raw = _Config()
    raw.fail_reads.add(state_key("badTask"))
    runner = _runner(good, raw=raw, sleep=_sleep)
    runner.tasks = [bad, good]
    with pytest.raises(asyncio.CancelledError):
        await runner.run_forever()
    assert sleeps == [5.0, 7.0]
    assert len(good.contexts) == 1
    assert ("badTask", "failed") in metrics["runs"]
    assert "close" in lock.calls


def test_retention_env_overrides_are_listed() -> None:
    env = {
        "DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS": "60", "JANITOR_MAIL_LOG_DRY_RUN": "false",
        "JANITOR_TICK_SECONDS": "5", "DATA_RETENTION_MAIL_LOG_DAYS_SECONDS": " ", "PATH": "/bin",
    }
    assert runner_module.retention_env_overrides(env) == [
        "DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS", "JANITOR_MAIL_LOG_DRY_RUN",
    ]


async def test_start_says_what_each_override_amounts_to(monkeypatch, caplog) -> None:
    for name in runner_module.retention_env_overrides():
        monkeypatch.delenv(name)
    for name, value in {
        "DATA_RETENTION_MAIL_LOG_SECONDS": "30 days",
        "DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS": "2592000",
        "DATA_RETENTION_USER_ACTIVITIES_SECONDS": "-5",
        "DATA_RETENTION_USER_BLOCKS_SECONDS": "inf",
        "JANITOR_MAIL_LOG_DRY_RUN": "off",
        "JANITOR_ORG_PURGE_DRY_RUN": " No ",
        "JANITOR_TOOLSET_CREDENTIAL_ORPHANS_DRY_RUN": "off",
    }.items():
        monkeypatch.setenv(name, value)

    async def _stop(_seconds) -> Never:
        raise asyncio.CancelledError

    runner = _runner(_Task(), sleep=_stop)
    runner.logger = logging.getLogger("janitor-test")
    with caplog.at_level(logging.WARNING, logger="janitor-test"), pytest.raises(asyncio.CancelledError):
        await runner.run_forever()
    listed = (
        "DATA_RETENTION_MAIL_LOG_SECONDS (ignored, not a number), "
        "DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS (2592000 s), "
        "DATA_RETENTION_USER_ACTIVITIES_SECONDS (0 s), "
        "DATA_RETENTION_USER_BLOCKS_SECONDS (not finite, cannot be used), "
        "JANITOR_MAIL_LOG_DRY_RUN (ignored, not true or false), "
        "JANITOR_ORG_PURGE_DRY_RUN (false), "
        "JANITOR_TOOLSET_CREDENTIAL_ORPHANS_DRY_RUN (ignored, not true or false)"
    )
    message = logged_line(caplog.records, logging.WARNING, "override the data retention settings").getMessage()
    assert message.endswith(f": {listed}")
    # The log formatter's redaction leaves the line readable.
    assert redact_secrets_in_text(message) == message


def test_a_window_that_is_not_finite_stops_the_settings_from_loading() -> None:
    """What the start-up line says of one: no task runs, so nothing is deleted with a default window either."""
    key = next(iter(k for k in DATA_RETENTION_DEFAULTS if k not in COUNT_KEYS))
    with pytest.raises(OverflowError):
        RetentionSettings.from_config({}, env={override_env_name(key): "inf"})
