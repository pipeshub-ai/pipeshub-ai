"""When a connector's field list is read, so that opening a ticket does not wait for it.

An open waits for a list only when there is none and none has been tried. Any other read runs beside the opens, one at a
time per connector, and ends by its own limit. It belongs to no open, so one that is cancelled leaves it running; when the
process stops, its event loop cancels what is left and waits for it.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from app.connectors.sources.atlassian.jira.enrichment.field_discovery import (
    Account,
    Answer,
    account_confirmed_lately,
    known_field_ids,
    list_is_fresh,
    note_new_credentials,
    sign_in_of,
)
from app.core.org_context import spawn_detached

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

#: Before a list that could not be renewed is tried again.
RENEW_AGAIN_AFTER_S = 600.0
#: The same for a first list, which no open waits for again: at first, and at most, as each failure doubles it.
READ_AGAIN_AFTER_S = 5.0
READ_AGAIN_AT_MOST_S = 60.0
#: How long an open waits to learn whether an issue Jira did not return is gone.
ACCOUNT_WAIT_S = 0.5

FieldIds = dict[str, list[str]]

# (what is read, connector_id) -> its latest read. This also holds the task, which the event loop does not.
_reads: dict[tuple[str, str], asyncio.Task[Any]] = {}
# connector_id -> when a list that could not be read or confirmed may be tried again.
_next_try: dict[str, float] = {}
# connector_id -> how long the next failure of a first list waits.
_first_wait: dict[str, float] = {}
# Reads started with credentials since replaced: held here until they end, and no open joins them.
_replaced: set[asyncio.Task[Any]] = set()


def _shared(what: str, connector_id: str, read: Callable[[], Coroutine[Any, Any, Any]]) -> asyncio.Task[Any]:
    """The read of this kind now running for the connector, else a new one; a read of another event loop cannot be waited for."""
    task = _reads.get((what, connector_id))
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = _reads[what, connector_id] = spawn_detached(read(), name=f"jira-{what}")
    return task


async def _read_list(
    connector_id: str, discover: Callable[[], Awaitable[FieldIds]], signed_in: int,
) -> FieldIds | Exception:
    """What ``discover`` gave, or raised: returned, since there may be no open left to raise it to."""
    try:
        result: FieldIds | Exception = await discover()
    except Exception as exc:
        result = exc
    if sign_in_of(connector_id) != signed_in:
        return result  # read with credentials since replaced: says nothing about when to read again
    if known_field_ids(connector_id) is None:
        wait = _first_wait.get(connector_id, READ_AGAIN_AFTER_S)
        _first_wait[connector_id] = min(2 * wait, READ_AGAIN_AT_MOST_S)
        _next_try[connector_id] = time.monotonic() + wait
        return result
    _first_wait.pop(connector_id, None)
    if list_is_fresh(connector_id):
        _next_try.pop(connector_id, None)
    else:
        _next_try[connector_id] = time.monotonic() + RENEW_AGAIN_AFTER_S
    return result


async def field_ids_for_open(connector_id: str, discover: Callable[[], Awaitable[FieldIds]]) -> FieldIds:
    """The curated field ids to open a ticket with; ``discover`` reads and keeps the list. Raises what a first read raised."""
    known = known_field_ids(connector_id)
    if list_is_fresh(connector_id):
        return known or {}
    tried = connector_id in _next_try
    if time.monotonic() >= _next_try.get(connector_id, float("-inf")):
        _shared("field-list", connector_id, lambda: _read_list(connector_id, discover, sign_in_of(connector_id)))
    if known is not None or tried:
        return known or {}
    result = await asyncio.shield(_reads["field-list", connector_id])
    if isinstance(result, Exception):
        raise result
    return result


def signed_in_again(connector_id: str) -> None:
    """The connector has new credentials: what failed with the old ones says nothing about them."""
    note_new_credentials(connector_id)
    for what in ("field-list", "account"):
        task = _reads.pop((what, connector_id), None)
        if task is not None and not task.done():
            _replaced.add(task)
            task.add_done_callback(_replaced.discard)
    _next_try.pop(connector_id, None)
    _first_wait.pop(connector_id, None)


async def is_signed_in(answer: Answer, check: Callable[[], Coroutine[Any, Any, bool]], deadline: float, *, ask: bool) -> bool:
    """Whether ``answer`` is to the connector's account, as known now. One that names no account counts while its credentials
    are in use: by a confirmation in the last minutes, or, with ``ask`` or when there is none, by ``check``. A slow check
    goes on for the next open, and ends no open later than ``deadline``."""
    if answer.account is not Account.UNKNOWN:
        return answer.account is Account.CONFIRMED
    confirmed = account_confirmed_lately(answer.connector_id)
    if answer.is_current() and (ask or not confirmed):
        task = _shared("account", answer.connector_id, check)
        time_left = deadline - asyncio.get_running_loop().time()
        done, _ = await asyncio.wait({task}, timeout=max(0.0, min(ACCOUNT_WAIT_S, time_left)))
        confirmed = task.result() if done else account_confirmed_lately(answer.connector_id)
    return confirmed and answer.is_current()
