"""
Connector Task Manager
Centralized manager for asyncio tasks running connector background processes.
Ensures at most one task per key is active at any time.
"""

import asyncio
import contextvars
import logging
from typing import Coroutine, Dict, Optional

from app.utils import error_class
from app.utils.request_context import (
    RequestContext,
    bind_context,
    get_context,
    new_system_root,
)


class SyncTaskManager:
    """
    Manages asyncio tasks for connector background processes, keyed by an
    arbitrary string (a connector id for syncs, a scoped request key for reindex).

    Guarantees:
    - At most one task per key at a time.
    - start_sync() cancels and awaits an existing task for the key first;
      start_if_idle() leaves it alone and declines instead.
    - Tasks are automatically removed from the registry when they finish.
    - All running tasks can be cancelled at shutdown via cancel_all().

    Instances hold strong references to their tasks in `_tasks`; the event loop
    keeps only weak ones, so an unreferenced task can be collected mid-flight.
    """

    def __init__(self, label: str = "Sync", lifecycle_level: int = logging.INFO) -> None:
        """``lifecycle_level``: the level of the started and completed lines, DEBUG
        where the task logs its own start and end (a sync's ``sync_run.*``)."""
        self.logger = logging.getLogger(__name__)
        self._tasks: Dict[str, asyncio.Task] = {}
        self._label = label
        self._lifecycle_level = lifecycle_level

    async def start_sync(self, key: str, coro: Coroutine) -> asyncio.Task:
        """
        Start a task for the given key.

        If a task is already running for this key, it is cancelled and awaited
        before the new task is created.

        Args:
            key: Unique identifier for the task (e.g. a connector id).
            coro: The coroutine to run (e.g. connector.run_sync()).

        Returns:
            The newly created asyncio.Task.
        """
        await self.cancel_sync(key)
        return self._spawn(key, coro)

    async def start_if_idle(self, key: str, coro: Coroutine) -> Optional[asyncio.Task]:
        """
        Start a task for the given key only if none is currently running for it.

        Unlike start_sync(), an in-flight task is left untouched and the new
        request is declined — used for reindex, where a redelivered Kafka event
        must not restart work that is already progressing.

        Returns the new task, or None if one was already live.
        """
        # No await between the check and the spawn, so this is atomic under a
        # single-threaded event loop.
        if self.is_running(key):
            # The caller already built the coroutine; closing it avoids
            # "coroutine was never awaited".
            coro.close()
            self.logger.info(
                f"{self._label} task already running for {key} - ignoring duplicate request"
            )
            return None
        return self._spawn(key, coro)

    def _spawn(self, key: str, coro: Coroutine) -> asyncio.Task:
        # Inherit the triggering request's or message's root. A background trigger, with
        # no root or a detached task's shared one, mints a fresh root per sync, keeping
        # the org a job scope set. The start line, the task and its done callback all run
        # in this one context, so they share the sync's root.
        context = contextvars.copy_context()
        ctx = get_context()
        if ctx is None or ctx.detached:
            context.run(bind_context, RequestContext(new_system_root(), org_id=ctx.org_id if ctx else None))

        task = asyncio.create_task(coro, name=f"{self._label.lower()}_{key}", context=context)
        self._tasks[key] = task

        # Auto-remove the task from the registry once it finishes
        task.add_done_callback(lambda t: self._on_task_done(key, t), context=context)

        context.run(self.logger.log, self._lifecycle_level, f"{self._label} task started for {key}")
        return task

    def request_stop(self, key: str) -> bool:
        """
        Cancel the task for `key` without awaiting its unwind.

        Safe to call from an HTTP handler or a serial consumer loop: a task
        stuck in a blocking call cannot be interrupted until it yields, so
        awaiting it (as cancel_sync does) could hang the caller for an
        unbounded time. The task's own cleanup still runs when the cancellation
        lands, and _on_task_done removes it from the registry — is_running()
        stays True until it has fully stopped.

        Returns True if a running task was cancelled, False if none was.
        """
        task = self._tasks.get(key)
        if task is None or task.done():
            return False
        self.logger.info(f"Stop requested for {self._label.lower()} task {key}")
        task.cancel()
        return True

    async def cancel_sync(self, key: str) -> None:
        """
        Cancel and await the task for the given key, if one is running.

        Args:
            key: Unique identifier for the task.
        """
        task = self._tasks.get(key)
        if task is None or task.done():
            return

        self.logger.info(f"Cancelling existing {self._label.lower()} task for {key}")
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            # CancelledError is expected; any other exception was already
            # handled inside the task itself.
            pass

        self.logger.info(f"{self._label} task cancelled for {key}")

    async def cancel_by_prefix(self, prefix: str) -> None:
        """
        Cancel every task whose key starts with `prefix`.

        Reindex keys are scoped per request (connector, target, filters), so a
        connector-wide cancel has to match on the connector id prefix rather
        than an exact key.
        """
        keys = [k for k in self._tasks if k.startswith(prefix)]
        if not keys:
            return

        self.logger.info(
            f"Cancelling {len(keys)} {self._label.lower()} task(s) matching prefix {prefix}"
        )
        await asyncio.gather(
            *(self.cancel_sync(k) for k in keys),
            return_exceptions=True,
        )

    def request_stop_by_prefix(self, prefix: str) -> int:
        """
        Non-awaiting counterpart to cancel_by_prefix; returns how many were
        cancelled. See request_stop for why the unwind is not awaited.
        """
        keys = [k for k in self._tasks if k.startswith(prefix)]
        return sum(1 for k in keys if self.request_stop(k))

    async def cancel_all(self) -> None:
        """
        Cancel all running tasks. Intended to be called at application shutdown.
        """
        keys = list(self._tasks.keys())
        if not keys:
            return

        self.logger.info(f"Cancelling all {self._label.lower()} tasks ({len(keys)}): {keys}")

        await asyncio.gather(
            *(self.cancel_sync(k) for k in keys),
            return_exceptions=True
        )

        self.logger.info(f"All {self._label.lower()} tasks cancelled")

    def deregister(self, key: str, task: Optional[asyncio.Task]) -> None:
        """Forget a task while it is still unwinding.

        Called when its lease ends, which is the moment the sync stops counting
        as running: the body has finished, the status is written and the lease is
        released, so a request arriving now is entitled to start. Left registered,
        it would decline the very resync its own finalizer is handing back —
        which is exactly what the old `ignore_local_task` flag existed to work
        around.
        """
        if task is not None and self._tasks.get(key) is task:
            del self._tasks[key]

    def is_running(self, key: str) -> bool:
        """
        Return True if a task is currently active for the given key.

        Args:
            key: Unique identifier for the task.
        """
        task = self._tasks.get(key)
        return task is not None and not task.done()

    def active_keys(self) -> list[str]:
        """Keys with a task still running.

        In-process only: another replica's syncs are invisible here, so treat a
        clear result as "nothing running *here*", not a global guarantee. The
        authoritative cross-replica signal is record indexingStatus in the graph.
        """
        return [key for key, task in self._tasks.items() if not task.done()]

    def tasks_with_prefix(self, prefix: str) -> list[asyncio.Task]:
        """The still-running tasks whose key starts with `prefix`."""
        return [task for key, task in self._tasks.items() if key.startswith(prefix) and not task.done()]

    def _on_task_done(self, key: str, task: asyncio.Task) -> None:
        """
        Callback invoked automatically when a task finishes (completed, cancelled,
        or raised an exception). Removes the task from the internal registry and
        logs any unexpected exception.
        """
        # Remove from registry only if this is still the registered task
        # (a newer task may have already replaced it)
        if self._tasks.get(key) is task:
            del self._tasks[key]

        if task.cancelled():
            self.logger.debug(f"{self._label} task for {key} was cancelled")
        elif (exc := task.exception()) is not None:
            # DEBUG when the task already logged it (a sync's sync_run.end), at whatever level it chose: an incomplete
            # sync's WARNING must not come back as an ERROR here. Full level otherwise (a cleanup error is a new one).
            already = error_class.logged_level(exc) is not None
            error_class.log_failure(
                self.logger, "task.failed", exc, level=logging.DEBUG if already else None,
                error_class=error_class.google_sign_in_class(exc),      # as sync_run.end, which LOG_LEVEL may have left out
                task_label=self._label.lower(), task_key=key,
            )
        else:
            self.logger.log(self._lifecycle_level, f"{self._label} task for {key} completed successfully")


# Sync tasks are owned by the SyncCoordinator, which holds its own instance so
# a task's lifetime matches the lease that admitted it. Reindex has no lease
# and its keys are per-request composites rather than connector ids, so it
# keeps a separate registry here — and separate is the point: reindex must
# never cancel an in-flight sync.
reindex_task_manager = SyncTaskManager(label="Reindex")
code_edge_build_task_manager = SyncTaskManager(label="Code edge build")
# Keyed by org and connector (EventService._handle_delete).
connector_delete_task_manager = SyncTaskManager(label="Connector delete")
