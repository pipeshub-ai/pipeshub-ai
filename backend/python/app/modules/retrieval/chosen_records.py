"""The records a person chose earlier in a conversation, as a request's setup learns them: ``apply_chosen_records``.

``edition_services.chosen_records`` may name the records chosen for a conversation, or report that they could not be
derived for this request. This module holds the types it answers with, the checks on that answer and the rule for
using it, so the code that sets a request up only has to call one function.

Contract of ``apply_chosen_records``:

- the seam runs under a timeout; ``asyncio.CancelledError`` propagates;
- ``None`` (the default) changes nothing: the request is as it is with no choice, and its answer is unchanged;
- a usable set of ids is kept in the request's state (``chosen_record_ids``) and makes the request *strict* about
  the review of what a knowledge call returns (``review_strict``);
- a failure is never silent: an error, a timeout, an answer that does not hold up, or an answer that itself says the
  records are unavailable leaves the request with no chosen records and *not* strict, so nothing is filtered by a
  choice that could not be loaded, and marks the request (``chosen_records_unavailable``) so its answer carries the
  notice (``chosen_records_notice``).
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from app.core.org_context import spawn_in_request

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

#: Shown on an answer whose request had chosen records that could not be loaded.
DEFAULT_CHOSEN_RECORDS_NOTICE = "An earlier choice could not be loaded for this answer."
#: The request-state key of the chosen records' ids (a tuple, sorted); absent or empty: none.
CHOSEN_RECORD_IDS_STATE_KEY = "chosen_record_ids"
#: The request-state key of the failure mark: whatever sets up the request sets it, before any tool runs.
CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY = "chosen_records_unavailable"
#: What a set may hold at most, and the shape of an id (the same bounds the harness contract holds).
MAX_CHOSEN_RECORDS: Final = 200
_RECORD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
#: Seconds the seam may take; running past it is a failure.
CHOSEN_RECORDS_TIMEOUT_SECONDS: Final = 5.0

_notice = DEFAULT_CHOSEN_RECORDS_NOTICE


def register_chosen_records_notice(text: str) -> None:
    """Replace the notice for the process (called once at startup by whatever provides the chosen records)."""
    global _notice  # noqa: PLW0603
    _notice = text.strip() or DEFAULT_CHOSEN_RECORDS_NOTICE


def chosen_records_notice() -> str:
    return _notice


@dataclass(frozen=True)
class ChosenRecords:
    """What the extension tells a request about its chosen records.

    ``record_ids``: the records chosen for the conversation. ``unavailable``: they could not be derived for this
    request (``record_ids`` must then be empty)."""

    record_ids: tuple[str, ...] = ()
    unavailable: bool = False


@dataclass(frozen=True)
class ChosenRecordsContext:
    """What the extension is told about a request: the verified caller and conversation, and the request's state
    (the same mapping the other extension hooks get)."""

    org_id: str
    user_id: str
    conversation_id: str
    state: Mapping[str, Any]


def chosen_records_unavailable(state: Mapping[str, Any]) -> bool:
    """Whether this request's chosen records could not be loaded, so its answer carries the notice."""
    return state.get(CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY) is True


def with_chosen_records_notice(text: str, state: Mapping[str, Any]) -> str:
    """``text`` followed by the notice when this request's chosen records could not be loaded; else ``text`` itself."""
    if not chosen_records_unavailable(state):
        return text
    notice = chosen_records_notice()
    return f"{text.rstrip()}\n\n{notice}" if text.strip() else notice


def _usable_ids(ids: object) -> tuple[str, ...] | None:
    """The set as the request keeps it (sorted, unique), or None when it does not hold up. Empty is usable."""
    if not isinstance(ids, tuple | list):
        return None
    unique: set[str] = set()
    for record_id in ids:
        if not isinstance(record_id, str) or not _RECORD_ID.match(record_id):
            return None
        unique.add(record_id)
    if len(unique) > MAX_CHOSEN_RECORDS:
        return None
    return tuple(sorted(unique))


def _mark_unavailable(state: dict[str, Any], reason: str) -> None:
    state[CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY] = True
    # Nothing a failed choice was meant to narrow by is applied, and nothing is made strict for it.
    state[CHOSEN_RECORD_IDS_STATE_KEY] = ()
    state["review_strict"] = False
    # The reason only: no ids and no text of a record.
    logger.warning("chosen_records.unavailable reason=%s", reason)


def _forget(task: asyncio.Future[Any]) -> None:
    """Read what the extension left behind once it ends, so nothing it raised is reported as never retrieved."""
    if not task.cancelled():
        task.exception()


async def apply_chosen_records(
    state: dict[str, Any], *, org_id: str, user_id: str, conversation_id: str,
) -> None:
    """Ask the extension for this request's chosen records and fold its answer into ``state``.

    Called once, from the verified request, before any tool runs. The default answer, ``None``, leaves ``state``
    untouched. ``CancelledError`` propagates; any other failure is a notice and no filtering (module docstring)."""
    # Imported here: the seam module imports this package's types lazily.
    from app import edition_services

    context = ChosenRecordsContext(org_id=org_id, user_id=user_id, conversation_id=conversation_id, state=state)
    # Not wait_for: it waits out an extension that swallows its cancellation and takes what it returns after the deadline.
    async def _ask() -> Any:  # noqa: ANN401 - whatever the extension answers
        return await edition_services.chosen_records(context)

    task = spawn_in_request(_ask(), name="chosen_records")
    try:
        done, _ = await asyncio.wait({task}, timeout=CHOSEN_RECORDS_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if not done:
        task.cancel()
        task.add_done_callback(_forget)
        _mark_unavailable(state, "timeout")
        return
    try:
        offered = task.result()
    except Exception as exc:
        _mark_unavailable(state, f"error:{type(exc).__name__}")
        return
    if offered is None:
        return
    if not isinstance(offered, ChosenRecords):
        _mark_unavailable(state, "invalid")
        return
    ids = _usable_ids(offered.record_ids)
    if ids is None or not isinstance(offered.unavailable, bool) or (offered.unavailable and ids):
        _mark_unavailable(state, "invalid")
        return
    if offered.unavailable:
        _mark_unavailable(state, "reported")
        return
    if ids:
        state[CHOSEN_RECORD_IDS_STATE_KEY] = ids
        state["review_strict"] = True


def apply_carried_chosen_records(
    state: dict[str, Any], record_ids: object, *, unavailable: bool,
) -> None:
    """Fold a set that was derived before the run started (a durable run's spec carries it) into ``state``, by the
    same rule as ``apply_chosen_records``: a usable set is kept and makes the request strict; no set, a set that does
    not hold up, or the report that it could not be derived leaves no chosen records and *not* strict, so nothing is
    filtered by a choice that could not be loaded.

    The notice for the failures is not added here: the run that carries the set also carries the report, and its own
    answer says so (``state`` is not marked, so the answer is not told twice)."""
    ids = _usable_ids(record_ids)
    if unavailable or ids is None:
        state[CHOSEN_RECORD_IDS_STATE_KEY] = ()
        state["review_strict"] = False
        if ids is None and not unavailable:
            logger.warning("chosen_records.unavailable reason=invalid")
        return
    if ids:
        state[CHOSEN_RECORD_IDS_STATE_KEY] = ids
        state["review_strict"] = True


__all__ = [
    "CHOSEN_RECORDS_TIMEOUT_SECONDS",
    "CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY",
    "CHOSEN_RECORD_IDS_STATE_KEY",
    "DEFAULT_CHOSEN_RECORDS_NOTICE",
    "MAX_CHOSEN_RECORDS",
    "ChosenRecords",
    "ChosenRecordsContext",
    "apply_carried_chosen_records",
    "apply_chosen_records",
    "chosen_records_notice",
    "chosen_records_unavailable",
    "register_chosen_records_notice",
    "with_chosen_records_notice",
]
