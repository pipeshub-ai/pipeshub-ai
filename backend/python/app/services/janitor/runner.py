"""The janitor loop: one coroutine that ticks every registered task in turn."""

from __future__ import annotations

import asyncio
import math
import os
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app import platform_events
from app.core.org_context import system
from app.services.janitor.lease import NullLock, janitor_lock
from app.services.janitor.settings import (
    JanitorNotSetUpError,
    env_bool,
    env_seconds,
    load_retention_settings,
    upper_snake,
)
from app.services.janitor.state import AttemptLedger, TaskState, load_state, save_state
from app.services.janitor.task import BatchResult, JanitorContext
from app.utils.error_class import error_text, log_failure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.modules.indexing.vector_membership_backfill import LeaderLock
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.task import JanitorTask

DEFAULT_STARTUP_GRACE_SECONDS = 120.0
DEFAULT_TICK_SECONDS = 60.0
BACKOFF_BASE_SECONDS = 60.0
# A run skipped on unreadable settings is tried again this soon, not a whole interval later: it may be a walk half done.
SETTINGS_RETRY_SECONDS = 60.0
COUNT_KEYS = ("processed", "deleted", "skipped", "failed")


class Outcome:
    NOT_LEADER = "not_leader"
    DISABLED = "disabled"
    NOT_DUE = "not_due"
    FINISHED = "finished"
    PAUSED = "paused"
    RUNNING = "running"  # saved with the first batch: a run cut short (crash, lost lease) resumes on the next tick
    LOST_LEASE = "lost_lease"
    FAILED = "failed"
    SETTINGS_UNREADABLE = "settings_unreadable"


def retention_env_overrides(env: Mapping[str, str] = os.environ) -> list[str]:
    """Set variables that shorten a window below its floor or force a task live; meant for tests, so said loudly."""
    return sorted(
        k for k, v in env.items()
        if v.strip() and (
            (k.startswith("DATA_RETENTION_") and k.endswith("_SECONDS"))
            or (k.startswith("JANITOR_") and k.endswith("_DRY_RUN"))
        )
    )


def _describe_override(name: str) -> str:
    """``NAME (value)``, with the value as the janitor reads it. Text it cannot read is not printed.

    Not ``NAME=value``: the log redaction masks such a pair when a task's name holds a word like ``credential``.
    """
    if name.endswith("_DRY_RUN"):
        dry_run = env_bool(name)
        return f"{name} ({'ignored, not true or false' if dry_run is None else str(dry_run).lower()})"
    seconds = env_seconds(name)
    if seconds is None:
        return f"{name} (ignored, not a number)"
    if math.isinf(seconds):  # no window can be made of it: reading the settings raises, and the tasks skip their run
        return f"{name} (not finite, cannot be used)"
    return f"{name} ({seconds:.15g} s)"


def interval_seconds(task: JanitorTask) -> float:
    override = env_seconds(f"JANITOR_{upper_snake(task.name)}_INTERVAL_SECONDS")
    return task.interval_seconds if override is None else override


def _due(state: TaskState, interval_ms: float, now_ms: int) -> bool:
    if state.next_at is not None and now_ms < state.next_at:
        return False
    if state.last_outcome in (Outcome.PAUSED, Outcome.RUNNING, Outcome.FAILED, Outcome.SETTINGS_UNREADABLE):
        # A paused run resumes on the next tick; a failed or skipped one once its retry time (next_at) has passed.
        return True
    return state.last_run_at is None or now_ms - state.last_run_at >= interval_ms


class JanitorRunner:
    def __init__(
        self,
        *,
        app_container: Any,  # noqa: ANN401 - the service's dependency-injection container
        graph_provider: IGraphDBProvider | None,
        tasks: Sequence[JanitorTask],
        settings_config: Callable[[], Awaitable[ConfigurationService]],
        raw_config: ConfigurationService,
        redis_config: Callable[[], Awaitable[Any]],
        logger: Logger,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        owner: str | None = None,
        max_batches_per_tick: int = 50,
        max_tick_seconds: float = 300.0,
    ) -> None:
        self.app_container = app_container
        self.graph_provider = graph_provider
        self.tasks = list(tasks)
        self.settings_config = settings_config
        self.raw_config = raw_config
        self.redis_config = redis_config
        self.logger = logger
        self.clock = clock
        self.sleep = sleep
        self.owner = owner or f"janitor:{uuid4().hex}"
        self.max_batches_per_tick = max_batches_per_tick
        self.max_tick_seconds = max_tick_seconds
        self._locks: dict[str, LeaderLock] = {}
        # An unleased task works on this host's own things, so it is due by this process's last run, not the shared one.
        self._local_runs: dict[str, int] = {}

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    def _is_due(self, task: JanitorTask, state: TaskState, interval_ms: float, now_ms: int) -> bool:
        if task.leased:
            return _due(state, interval_ms, now_ms)
        last = self._local_runs.get(task.name)
        return last is None or now_ms - last >= interval_ms

    async def _lock(self, task: JanitorTask) -> LeaderLock:
        lock = self._locks.get(task.name)
        if lock is None:
            lock = (
                janitor_lock(self.logger, await self.redis_config(), task.name, self.owner)
                if task.leased else NullLock()
            )
            self._locks[task.name] = lock
        return lock

    async def _save(self, task: JanitorTask, state: TaskState) -> None:
        await save_state(self.raw_config, task.name, state)

    async def tick(self, task: JanitorTask) -> str:
        """One task: run it if it is due and this process holds its lease; return an ``Outcome``."""
        interval_ms = interval_seconds(task) * 1000
        state = await load_state(self.raw_config, task.name)
        if not self._is_due(task, state, interval_ms, self._now_ms()):
            return Outcome.NOT_DUE
        try:
            lock = await self._lock(task)
        except Exception as exc:
            self.logger.warning("Janitor %s skipped this tick; its lease is not available: %s", task.name, error_text(exc))
            platform_events.emit("janitor.task.ran", task=task.name, outcome=Outcome.NOT_LEADER)
            return Outcome.NOT_LEADER
        if not await lock.try_acquire():
            self.logger.debug("Janitor %s: not leader", task.name)
            platform_events.emit("janitor.task.ran", task=task.name, outcome=Outcome.NOT_LEADER)
            return Outcome.NOT_LEADER
        try:
            outcome = await self._run(task, lock, interval_ms)
        finally:
            await lock.release()
        platform_events.emit("janitor.task.ran", task=task.name, outcome=outcome)
        return outcome

    async def _run(self, task: JanitorTask, lock: LeaderLock, interval_ms: float) -> str:
        # Read again under the lease: another replica may have run the task since the first read.
        state = await load_state(self.raw_config, task.name)
        now = self._now_ms()
        if not self._is_due(task, state, interval_ms, now):
            return Outcome.NOT_DUE
        if not task.leased:
            self._local_runs[task.name] = now
        try:
            settings_config = await self.settings_config()
            settings = await load_retention_settings(settings_config)
        except Exception as exc:
            # Nothing runs on unknown settings: the defaults could be shorter than what the admin chose. Before setup there
            # is nothing to read or clean, so a fresh install logs it at debug.
            log = self.logger.debug if isinstance(exc, JanitorNotSetUpError) else self.logger.error
            log("Janitor %s skipped: the data retention settings could not be read: %s", task.name, exc)
            retry_ms = int(min(interval_ms, SETTINGS_RETRY_SECONDS * 1000))
            state.last_outcome = Outcome.SETTINGS_UNREADABLE
            state.next_at = now + retry_ms
            if not task.leased:
                self._local_runs[task.name] = now - int(interval_ms) + retry_ms
            await self._save(task, state)
            return Outcome.SETTINGS_UNREADABLE
        switches = settings.task(task.name, default_enabled=task.default_enabled, default_dry_run=task.default_dry_run)
        state.enabled, state.dry_run = switches.enabled, switches.dry_run
        if not switches.enabled:
            state.last_run_at = now
            state.last_outcome = Outcome.DISABLED
            await self._save(task, state)
            return Outcome.DISABLED
        if state.last_outcome not in (Outcome.PAUSED, Outcome.RUNNING):
            state.last_counts = {}
        counts = {k: int(state.last_counts.get(k, 0)) for k in COUNT_KEYS}
        state.last_run_at = now
        state.last_outcome = Outcome.RUNNING
        ledger = AttemptLedger(state, now_ms=now, logger=self.logger)
        deadline = self.clock() + self.max_tick_seconds
        batches = 0
        with system(f"janitor.{task.name}"):
            while True:
                if batches and not await lock.refresh():
                    self.logger.warning("Janitor %s lost its lease after %d batch(es); it stops here", task.name, batches)
                    return Outcome.LOST_LEASE
                ctx = JanitorContext(
                    app_container=self.app_container,
                    graph_provider=self.graph_provider,
                    config_service=settings_config,
                    raw_config_service=self.raw_config,
                    settings=settings,
                    task=switches,
                    cursor=dict(state.cursor),
                    attempts=ledger,
                    now_ms=self._now_ms(),
                    logger=self.logger,
                )
                started = self.clock()
                try:
                    result = await asyncio.wait_for(task.run_batch(ctx), timeout=self.max_tick_seconds)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    return await self._failed(task, state, counts, interval_ms, exc)
                platform_events.emit("janitor.batch.finished", task=task.name, duration_seconds=max(0.0, self.clock() - started))
                batches += 1
                self._apply(task, state, counts, result, dry_run=switches.dry_run)
                outcome = None
                if not result.more:
                    outcome = Outcome.FINISHED
                elif batches >= self.max_batches_per_tick or self.clock() >= deadline:
                    outcome = Outcome.PAUSED
                if outcome is not None:
                    state.last_outcome = outcome
                    state.consecutive_failures = 0
                    state.next_at = None
                    if outcome == Outcome.FINISHED:
                        state.last_finished_at = self._now_ms()
                # Saved after every batch: a crash resumes from the last saved cursor.
                await self._save(task, state)
                if outcome is not None:
                    self.logger.info(
                        "janitor %s %s: %s%s", task.name, outcome,
                        ", ".join(f"{k} {counts[k]}" for k in COUNT_KEYS), " (dry-run)" if switches.dry_run else "",
                    )
                    return outcome

    def _apply(self, task: JanitorTask, state: TaskState, counts: dict[str, int], result: BatchResult, *, dry_run: bool) -> None:
        for key in COUNT_KEYS:
            counts[key] += max(0, int(getattr(result, key)))
        state.last_counts = dict(counts)
        for key in ("deleted", "skipped", "failed"):
            platform_events.emit(
                "janitor.items.processed", task=task.name, result=key, count=int(getattr(result, key)), dry_run=dry_run
            )
        if result.cursor is not None:
            state.cursor = result.cursor
        if result.backlog is not None:
            state.backlog = result.backlog
            platform_events.emit("janitor.backlog.measured", task=task.name, pending=result.backlog)
        if dry_run and result.deleted:
            self.logger.info(
                "janitor %s dry-run: would delete %d (%s)", task.name, result.deleted,
                f"processed {result.processed}, skipped {result.skipped}, failed {result.failed}",
            )

    async def _failed(
        self, task: JanitorTask, state: TaskState, counts: dict[str, int], interval_ms: float, exc: BaseException,
    ) -> str:
        state.consecutive_failures += 1
        state.last_outcome = Outcome.FAILED
        state.last_counts = dict(counts)
        backoff_ms = min(interval_ms, BACKOFF_BASE_SECONDS * 1000 * 2 ** state.consecutive_failures)
        state.next_at = self._now_ms() + int(backoff_ms)
        # It resumes from its cursor: an outage is a WARNING on each tick, our own bug an ERROR.
        log_failure(
            self.logger, "janitor.batch_failed", exc, include_error_text=False,
            janitor_task=task.name, consecutive=state.consecutive_failures,
        )
        await self._save(task, state)
        return Outcome.FAILED

    async def run_forever(self) -> None:
        """Wait JANITOR_STARTUP_GRACE_SECONDS, then every JANITOR_TICK_SECONDS tick each task in registry order."""
        grace = env_seconds("JANITOR_STARTUP_GRACE_SECONDS")
        tick_seconds = env_seconds("JANITOR_TICK_SECONDS") or DEFAULT_TICK_SECONDS
        self.logger.info("Janitor started with %d task(s): %s", len(self.tasks), ", ".join(t.name for t in self.tasks))
        if overrides := retention_env_overrides():
            self.logger.warning(
                "Janitor: these variables override the data retention settings, the floors and dry-run included: %s",
                ", ".join(_describe_override(name) for name in overrides),
            )
        try:
            await self.sleep(DEFAULT_STARTUP_GRACE_SECONDS if grace is None else grace)
            while True:
                for task in self.tasks:
                    try:
                        await self.tick(task)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        log_failure(self.logger, "janitor.tick_failed", e, include_error_text=False, janitor_task=task.name)
                        platform_events.emit("janitor.task.ran", task=task.name, outcome=Outcome.FAILED)
                await self.sleep(tick_seconds)
        finally:
            for lock in self._locks.values():
                try:
                    await lock.release()
                    await lock.close()
                except Exception as exc:
                    self.logger.debug("Janitor lease close failed: %s", error_text(exc))


def janitor_disabled() -> bool:
    return os.getenv("JANITOR_DISABLED", "").strip().lower() == "true"
