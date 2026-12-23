"""`KVBackedRunCancellationRegistry`: cross-process cancellation fan-out
over a `KeyValueStore` (Redis or etcd — see `factory.py`), for a
multi-worker/multi-replica query service where a cancel POST can land on
a process that doesn't own the run.

Composes `InProcessRunCancellationRegistry` for the common same-process
case (the owning worker's own `cancel()` call sets the token directly, no
KV round trip) and layers cross-process delivery on top: a `cancel()` that
misses locally publishes the requester's identity to
`state:chat:run:{run_id}:cancel`; `register()`'s per-run watcher task polls that
key on the OWNING worker and, once it appears, re-runs it through the
SAME `InProcessRunCancellationRegistry.cancel()` owner check before
touching the local token — a non-owning worker has no `RunOwner` to
validate against, so publishing must never be mistaken for an
authoritative decision; only the owning worker's watcher can make one.

`register()` also marks the run live at `state:chat:run:{run_id}:live` (renewed by
the watcher, removed by `unregister()`), so a cancel for a run that already
finished, or never existed, answers "not_found". The cancel is published all
the same: a worker that writes no marker (an older version during a rolling
upgrade) or whose marker write failed still acts on it.

A person who is deactivated or removed has all their runs stopped at once:
`stop_runs_of_user()` writes one key for the person, which every watcher of
their runs reads next to its own cancel key.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING

from pydantic import ValidationError

from app.agents.agent_loop.cancellation.in_process import (
    InProcessRunCancellationRegistry,
)
from app.agents.agent_loop.cancellation.policy import CancelRequester
from app.core.org_context import spawn_in_request
from app.utils import error_class
from app.utils.logging_fields import log_once

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from app.agent_loop_lib.core.context import CancellationToken
    from app.agents.agent_loop.cancellation.registry import CancelOutcome, RunOwner
    from app.config.key_value_store import KeyValueStore

__all__ = ["KVBackedRunCancellationRegistry", "stop_runs_of_user"]

# Under `state:`, the runtime leases every service role may write: on the PostgreSQL store the query role may not write
# `chat:run:` keys, so the marker and a cross-process cancel were refused there (and the marker was retried every tick).
_KEY_PREFIX = "state:chat:run:"
_KEY_SUFFIX = ":cancel"
# Bounds a leaked key if a producer's `finally` never runs (process killed
# mid-run) — not the normal cleanup path, `unregister()` deletes it.
_TTL_SECONDS = 600
_LIVE_SUFFIX = ":live"
# Well inside the TTL, so a run longer than the TTL is never read as finished.
_LIVE_RENEW_SECONDS = _TTL_SECONDS / 3
_POLL_INTERVAL_SECONDS = 2.0
_POLL_WARNING_KEY = "cancellation:kv_poll_failed"
_POLL_WARNING_INTERVAL_SECONDS = 60.0
_MARK_WARNING_KEY = "cancellation:kv_mark_live_failed"
_USER_KEY_PREFIX = "state:chat:user:"
# Several polls, so one failed read does not miss it, and short, so a person switched on again soon is not stopped.
_USER_STOP_TTL_SECONDS = 20


def _key(run_id: str) -> str:
    return f"{_KEY_PREFIX}{run_id}{_KEY_SUFFIX}"


def _live_key(run_id: str) -> str:
    return f"{_KEY_PREFIX}{run_id}{_LIVE_SUFFIX}"


def _user_stop_key(org_id: str, user_id: str) -> str:
    return f"{_USER_KEY_PREFIX}{org_id}:{user_id}:stop"


async def stop_runs_of_user(kv: "KeyValueStore[str]", org_id: str, user_id: str) -> None:
    """Stop every run of this person, on any worker, within a poll."""
    await kv.create_key(_user_stop_key(org_id, user_id), "1", overwrite=True, ttl=_USER_STOP_TTL_SECONDS)


async def allow_runs_of_user(kv: "KeyValueStore[str]", org_id: str, user_id: str) -> None:
    """Take back ``stop_runs_of_user``: a run this person starts from now on is not stopped."""
    await kv.delete_key(_user_stop_key(org_id, user_id))


class _BatchedReads:
    """The cancel keys the watchers read in one loop iteration, read from the store together (``get_keys``).

    Every watcher wakes on the same poll tick, so a process running N turns reads the store once a tick, not N
    times. A store without ``get_keys`` is read one key at a time, as before. A failed read fails every waiter.
    """

    def __init__(self, store: "KeyValueStore[str]") -> None:
        self._store = store
        self._pending: dict[str, list[asyncio.Future]] = {}

    async def get(self, key: str) -> str | None:
        loop = asyncio.get_running_loop()
        if not self._pending:
            # Runs after every watcher woken in this iteration has asked.
            loop.call_soon(lambda: _spawn_read(self._flush()))
        future = loop.create_future()
        self._pending.setdefault(key, []).append(future)
        return await future

    async def _flush(self) -> None:
        pending, self._pending = self._pending, {}
        try:
            get_keys = getattr(self._store, "get_keys", None)
            found = await get_keys(list(pending)) if get_keys else {key: await self._store.get_key(key) for key in pending}
        except Exception as e:
            for futures in pending.values():
                for future in futures:
                    if not future.done():
                        future.set_exception(e)
            return
        for key, futures in pending.items():
            for future in futures:
                if not future.done():
                    future.set_result(found.get(key))


def _spawn_read(coro: "Coroutine[object, object, None]") -> None:
    task = spawn_in_request(coro)
    _READS.add(task)
    task.add_done_callback(_READS.discard)


# Holds the flush tasks until they finish (the loop keeps only weak references).
_READS: set[asyncio.Task] = set()


class KVBackedRunCancellationRegistry:
    def __init__(self, store: "KeyValueStore[str]", logger_: logging.Logger | None = None) -> None:
        self._store = store
        self._local = InProcessRunCancellationRegistry()
        self._watchers: dict[str, asyncio.Task] = {}
        self._reads = _BatchedReads(store)
        self._log = logger_ or logging.getLogger(__name__)

    async def is_active(self, run_id: str) -> bool:
        return await self._local.is_active(run_id)

    async def register(self, run_id: str, token: "CancellationToken", owner: RunOwner) -> None:
        # Marked before the local entry: a caller cancelled at this await leaves no local entry
        # behind without a watcher (the caller's cleanup only runs once register returns).
        marked = await self._mark_live(run_id)
        await self._local.register(run_id, token, owner)
        self._watchers[run_id] = asyncio.create_task(self._watch(run_id, token, owner, marked=marked))

    async def cancel(self, run_id: str, requester: CancelRequester) -> CancelOutcome:
        outcome = await self._local.cancel(run_id, requester)
        if outcome != "not_found":
            # This worker owns the run — "cancelled"/"forbidden" are both
            # authoritative; no cross-process write needed either way.
            return outcome
        try:
            live = bool(await self._store.get_key(_live_key(run_id)))
        except Exception as e:
            # Unknown is not "finished".
            error_class.log_failure(
                self._log, "cancellation.live_marker_read_failed", e,
                level=logging.WARNING, include_error_text=False, run_id=run_id,
            )
            live = True
        try:
            # Published even without a marker: an owner that writes none still acts on it.
            await self._store.create_key(
                _key(run_id), requester.model_dump_json(), overwrite=True, ttl=_TTL_SECONDS,
            )
        except Exception as e:
            error_class.log_failure(
                self._log, "cancellation.publish_failed", e,
                level=logging.WARNING, include_error_text=False, run_id=run_id,
            )
            return "not_found"
        # "Delivered", not "confirmed" — the owning worker's watcher
        # re-validates `requester` itself before touching its local token.
        return "cancelled" if live else "not_found"

    async def unregister(self, run_id: str) -> None:
        await self._local.unregister(run_id)
        watcher = self._watchers.pop(run_id, None)
        if watcher is not None:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        for key in (_live_key(run_id), _key(run_id)):
            try:
                await self._store.delete_key(key)
            except Exception as e:
                error_class.log_failure(
                    self._log, "cancellation.key_delete_failed", e,
                    level=logging.DEBUG, include_error_text=False, run_id=run_id,
                )

    async def _mark_live(self, run_id: str) -> bool:
        try:
            await self._store.create_key(_live_key(run_id), "1", overwrite=True, ttl=_TTL_SECONDS)
        except Exception as e:
            # The run goes on; the watcher writes the marker again on its next tick.
            level = logging.WARNING if log_once(_MARK_WARNING_KEY, _POLL_WARNING_INTERVAL_SECONDS) else logging.DEBUG
            error_class.log_failure(
                self._log, "cancellation.mark_live_failed", e, level=level, include_error_text=False, run_id=run_id,
            )
            return False
        return True

    async def _watch(self, run_id: str, token: "CancellationToken", owner: RunOwner, *, marked: bool = True) -> None:
        loop = asyncio.get_running_loop()
        marked_at: float | None = loop.time() if marked else None
        try:
            while not token.is_cancelled:
                # On the shared tick (a multiple of the interval), so the watchers' reads go out as one.
                await asyncio.sleep(_POLL_INTERVAL_SECONDS - loop.time() % _POLL_INTERVAL_SECONDS)
                # A failed write is retried on the next tick, not at the next renewal, so a cancel on
                # another worker finds the run soon after the store recovers.
                if (marked_at is None or loop.time() - marked_at >= _LIVE_RENEW_SECONDS) and await self._mark_live(run_id):
                    marked_at = loop.time()
                try:
                    raw, stopped = await asyncio.gather(
                        self._reads.get(_key(run_id)), self._reads.get(_user_stop_key(owner.org_id, owner.user_id)),
                    )
                except Exception:
                    # The store raises without logging; a WARNING now and then shows a
                    # partition between this worker and the store, without one line per tick.
                    level = logging.WARNING if log_once(_POLL_WARNING_KEY, _POLL_WARNING_INTERVAL_SECONDS) else logging.DEBUG
                    self._log.log(
                        level, "KVBackedRunCancellationRegistry: poll failed for run_id=%s",
                        run_id, exc_info=True,
                    )
                    continue
                if stopped:
                    await self._local.cancel(run_id, CancelRequester(user_id=owner.user_id, org_id=owner.org_id))
                    return
                if not raw:
                    continue
                try:
                    requester = CancelRequester.model_validate_json(raw)
                except (ValidationError, ValueError):
                    self._log.warning(
                        "KVBackedRunCancellationRegistry: malformed cancel payload for run_id=%s",
                        run_id,
                    )
                    continue
                outcome = await self._local.cancel(run_id, requester)
                if outcome == "cancelled":
                    return
                if outcome == "forbidden":
                    # Keep watching — a mismatched requester published now
                    # does not preclude the RIGHT requester publishing a
                    # later cancel to the same key (`overwrite=True`), which
                    # a later poll tick would then see and accept.
                    self._log.warning(
                        "KVBackedRunCancellationRegistry: rejected cross-process cancel for "
                        "run_id=%s (requester org/user mismatch)", run_id,
                    )
                    continue
                # "not_found": the local entry is already gone — unregister()
                # raced this poll tick, or the run ended between the KV read
                # and this check. Nothing left to watch for.
                return
        except asyncio.CancelledError:
            pass
