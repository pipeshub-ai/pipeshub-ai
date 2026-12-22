"""The people and types a chat or agent turn holds every one of its searches to, and the dates it holds its search and
``find_records`` to.

A turn's ``filters.people`` and ``filters.types`` ride in its ``filters``; its dates arrive as the four top-level
fields of the chat body and are carried as a ``time_range`` (the providers' ``source_*_ms`` keys) under
``TURN_TIME_RANGE_KEY`` in the turn's query and ``TURN_TIME_RANGE_STATE_KEY`` in its tool state. Each search the
turn makes (the prefetch, ``search``, the timeline search and the exact record query ``find_records``) adds them; a
tool's own date arguments intersect with the turn's dates and never replace them. Navigation, the file listing, the
person, entity and value lookups (``find_records_by_*``, ``search_by_entities``), ``search_entities``,
``find_co_mentioned_entities`` and the record scope ``search(entity_ids=...)`` and the timeline search build hold
their records to the same dates inside their graph queries (``turn_window``). A read by id or url (``fetch_record``,
``lookup_record``, the record ``navigate`` opens) holds the record to them as search does (``scope.ids_by_turn_dates``),
so an answer cites nothing from outside them whichever tool reached it; a chat attachment and a container always pass.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from harness_core.contracts.canonical_json import canonical_sha256

if TYPE_CHECKING:
    from collections.abc import Mapping



class _DatedBody(Protocol):
    createdAfter: str | None
    createdBefore: str | None
    modifiedAfter: str | None
    modifiedBefore: str | None


_Body = TypeVar("_Body", bound=_DatedBody)

TURN_TIME_RANGE_KEY = "timeRange"
TURN_TIME_RANGE_STATE_KEY = "turn_time_range"

_AFTER_KEYS = ("source_created_after_ms", "source_updated_after_ms")
_BEFORE_KEYS = ("source_created_before_ms", "source_updated_before_ms")


def turn_time_range(
    created_after: str | None,
    created_before: str | None,
    modified_after: str | None,
    modified_before: str | None,
) -> dict[str, int] | None:
    """The turn's dates as a ``time_range``, or None without any.

    Raises:
        ValueError: a date the route's validation should already have refused.
    """
    from app.agents.actions.knowledge_graph.ops.time_range import parse_time_range

    time_range, error = parse_time_range(
        created_after=created_after,
        created_before=created_before,
        modified_after=modified_after,
        modified_before=modified_before,
        quote_values=False,
    )
    if error is not None:
        raise ValueError("invalid turn dates")
    return time_range


def validate_turn_dates(query: _Body) -> _Body:
    """For a chat body's ``model_validator(mode="after")``: a date bound no search can hold is refused, in the
    request's field names and without the rejected value, as ``/search`` refuses it."""
    from app.agents.actions.knowledge_graph.ops.time_range import date_bounds_error

    error = date_bounds_error(
        query.createdAfter, query.createdBefore, query.modifiedAfter, query.modifiedBefore,
    )
    if error is not None:
        raise ValueError(error)
    return query


def request_turn_time_range(query: _DatedBody) -> dict[str, int] | None:
    """The chat body's four date fields as the turn's ``time_range`` (None without any). ``validate_turn_dates``
    already refused a body whose dates cannot be read."""
    return turn_time_range(query.createdAfter, query.createdBefore, query.modifiedAfter, query.modifiedBefore)


def intersect_time_ranges(
    turn: Mapping[str, Any] | None, own: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """``own`` (a search's own bounds) held inside ``turn``: the later after-bound and the earlier before-bound of
    each date. Either alone is returned as it is; flags such as ``dated_only`` are ``own``'s."""
    if not turn:
        return dict(own) if own else None
    merged: dict[str, Any] = dict(own or {})
    for key in _AFTER_KEYS:
        if turn.get(key) is not None:
            merged[key] = turn[key] if merged.get(key) is None else max(merged[key], turn[key])
    for key in _BEFORE_KEYS:
        if turn.get(key) is not None:
            merged[key] = turn[key] if merged.get(key) is None else min(merged[key], turn[key])
    return merged


_WINDOW_MARK = "~"
_TAG_LENGTH = 10
# Only a tag ``window_cursor`` printed ends a cursor: a "~" elsewhere (inside a JSON cursor) is part of the offset.
_WINDOW_SUFFIX = re.compile(rf"{re.escape(_WINDOW_MARK)}([0-9a-f]{{{_TAG_LENGTH}}})$")


def _window_tag(window: Mapping[str, Any]) -> str:
    return canonical_sha256(dict(window))[:_TAG_LENGTH]


def _split_tag(cursor: str) -> tuple[str, str | None]:
    found = _WINDOW_SUFFIX.search(cursor)
    return (cursor[:found.start()], found.group(1)) if found else (cursor, None)


def window_cursor(cursor: str | None, window: Mapping[str, Any] | None) -> str | None:
    """The cursor a tool prints for a page read under the turn's dates ``window`` (``turn_window``): it names them, so
    the next call can tell a page of another window from one of this. Without dates it is printed as it was."""
    if not cursor or not window:
        return cursor
    return f"{cursor}{_WINDOW_MARK}{_window_tag(window)}"


def cursor_offset(cursor: str | None) -> str | None:
    """The part of a printed cursor before its window tag, whatever dates it names."""
    return _split_tag(cursor)[0] if cursor else cursor


def unwindowed_cursor(cursor: str | None, window: Mapping[str, Any] | None) -> str | None:
    """The cursor ``window_cursor`` was given, refused when it was printed under other dates than ``window`` (or under
    dates when the turn has none, or without them when it has): it resumes a different set of records, so it would
    skip or repeat some. Without dates an untagged cursor is returned exactly as given."""
    if not cursor:
        return cursor
    offset, tag = _split_tag(cursor.strip())
    if (tag is not None) != bool(window) or (tag is not None and tag != _window_tag(window or {})):
        raise ValueError(
            f"Invalid cursor {cursor!r} - it was issued for other dates than this conversation's. "
            "Omit it to start from the first page."
        )
    return offset if tag is not None else cursor


# Said beside an empty or short answer of a tool the turn's dates held, so "none" is not read as "none at all".
TURN_DATES_NOTE = (
    "Only records inside the dates this conversation is filtered to were looked at; more may exist outside them."
)


def turn_window(state: Mapping[str, Any] | None, own: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """The dates a tool's graph reads are held to: the turn's (from its state only, never from a tool's arguments),
    with the call's own bounds ``own`` narrowing inside them. None when neither has any."""
    turn = (state or {}).get(TURN_TIME_RANGE_STATE_KEY) or None
    return intersect_time_ranges(turn, own) or None


def token_user_id_of(state: Mapping[str, Any] | None) -> str | None:
    """The person whose token started the turn: the only one ``self`` in ``filters.people`` names. A service-account
    agent's knowledge is read as its own identity (``knowledge_user_id``); this is never that identity."""
    user_info = (state or {}).get("user_info")
    token_user = user_info.get("userId") if isinstance(user_info, dict) else None
    token_user = token_user or (state or {}).get("user_id")
    return token_user if isinstance(token_user, str) and token_user else None


def turn_record_filters(filters: Mapping[str, Any] | None) -> dict[str, Any]:
    """The turn's ``people`` from its ``filters``."""
    from app.services.graph_db.interface.graph_db_provider import PEOPLE_FILTER_KEY

    found = filters or {}
    return {key: found[key] for key in (PEOPLE_FILTER_KEY,) if found.get(key) is not None}


__all__ = [
    "TURN_TIME_RANGE_KEY",
    "TURN_DATES_NOTE",
    "TURN_TIME_RANGE_STATE_KEY",
    "intersect_time_ranges",
    "turn_window",
    "token_user_id_of",
    "turn_record_filters",
    "request_turn_time_range",
    "turn_time_range",
    "validate_turn_dates",
]
