"""Saving the credentials a refresh produced into the record they belong to."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any, TypeVar

from app.config.configuration_service import (
    NO_CHANGE,
    ConfigurationService,
    update_config_changed,
)
from app.core.org_context import spawn_in_request
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Coroutine, Iterable

    from app.utils.credential_refresh_log import Attempt

T = TypeVar("T")

# How long stop() waits for the refreshes it cancelled. A token request usually ends within a second; the process is killed
# 40 s after its SIGTERM (``DRAIN_WAIT_S`` in ``process_monitor.sh``), and two services stop one after the other.
STOP_WAIT_SECONDS = 10.0


async def finish_before_cancel(work: Coroutine[Any, Any, T], attempt: Attempt | None = None) -> T:
    """Run work that must not be cut in half. A caller cancelled meanwhile is cancelled only once the work has ended, and
    ``attempt`` then carries how it ended, for the refresh's end line.

    Its main use is a token exchange together with the save of what it returned: a provider that rotates refresh tokens has
    spent the old one when it answers, so stopping between the two loses the sign-in. The caller keeps its locks until then,
    so nobody else spends the old token either."""
    task = spawn_in_request(work)
    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        if not task.cancelled():
            error = task.exception()
            if attempt is not None:
                attempt.exchange_ended, attempt.error = True, error
        raise
    if attempt is not None:
        attempt.exchange_ended = True
    return result


async def cancel_and_wait(
    tasks: Iterable[asyncio.Task], logger: logging.Logger, *, already_cancelled: Collection[asyncio.Task] = (),
) -> None:
    """Cancel a stopping service's tasks and give one that is exchanging a token ``STOP_WAIT_SECONDS`` to save it: what is
    still running when the event loop closes is cut off where it stands. ``already_cancelled`` are only waited for: a second
    cancel could interrupt one that is releasing its lock."""
    current = asyncio.current_task()
    cancelled = [task for task in tasks if task is not current and task not in already_cancelled]
    for task in cancelled:
        task.cancel()
    running = {task for task in (*cancelled, *already_cancelled) if task is not current and not task.done()}
    if not running:
        return
    _, unfinished = await asyncio.wait(running, timeout=STOP_WAIT_SECONDS)
    if unfinished:
        log_event(logger, "credential_refresh.stop_timeout", level=logging.WARNING, count=len(unfinished))


def stored_refresh_token(record: dict[str, Any]) -> str | None:
    """Where a connector, toolset or MCP record keeps the refresh token: ``credentials.refresh_token``."""
    stored = record.get("credentials")
    return stored.get("refresh_token") if isinstance(stored, dict) else None


def credentials_mutator(
    new_credentials: dict[str, Any],
    used_refresh_token: str | None,
    extra: dict[str, Any] | None = None,
    refresh_token_of: Callable[[dict[str, Any]], str | None] = stored_refresh_token,
) -> Callable[[Any], Any]:
    """The ``update_config`` mutator that applies a refresh's new credentials to the record as stored.

    Applied only while the stored value is a record whose credentials still hold the refresh token this refresh used:
    a record removed meanwhile (a disconnect) is not created again, and a newer sign-in is not overwritten. Otherwise
    ``NO_CHANGE``. The other fields of the record are the stored ones, never an earlier read's."""

    def apply(current: Any) -> Any:  # noqa: ANN401
        if not isinstance(current, dict):
            return NO_CHANGE
        if refresh_token_of(current) != used_refresh_token:
            return NO_CHANGE
        return {**current, **(extra or {}), "credentials": new_credentials}

    return apply


def credentials_match(stored: Any, new_credentials: dict[str, Any]) -> bool:  # noqa: ANN401
    return (
        isinstance(stored, dict)
        and stored.get("access_token") == new_credentials.get("access_token")
        and stored.get("refresh_token") == new_credentials.get("refresh_token")
    )


async def store_refreshed_credentials(
    kv: ConfigurationService,
    key: str,
    new_credentials: dict[str, Any],
    used_refresh_token: str | None,
    extra: dict[str, Any] | None = None,
    refresh_token_of: Callable[[dict[str, Any]], str | None] = stored_refresh_token,
) -> str:
    """One guarded write of a refresh's credentials. Answers:

    * ``"stored"``: this call wrote them;
    * ``"already"``: nothing was written because the record already holds them (an earlier write of the same refresh);
    * ``"superseded"``: the record was removed, or holds another refresh token (a newer sign-in): nothing was written,
      and the refresh has not been stored;
    * ``"refused"``: the store did not take the write, so a retry may succeed.
    A store that cannot be reached raises."""
    latest = await kv.get_config(
        key, default=None, use_cache=False, raise_on_error=True
    )
    if isinstance(latest, dict) and credentials_match(
        latest.get("credentials"), new_credentials
    ):
        return "already"  # an earlier write of this refresh (the provider's own) holds them: no second write
    changed = await update_config_changed(
        kv,
        key,
        credentials_mutator(
            new_credentials, used_refresh_token, extra, refresh_token_of
        ),
    )
    if changed:
        return "stored"
    latest = await kv.get_config(
        key, default=None, use_cache=False, raise_on_error=True
    )
    if isinstance(latest, dict) and credentials_match(
        latest.get("credentials"), new_credentials
    ):
        return "already"
    if not isinstance(latest, dict) or refresh_token_of(latest) != used_refresh_token:
        return "superseded"
    return "refused"
