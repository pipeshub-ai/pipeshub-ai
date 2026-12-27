"""ISO 8601 date parsing for time-aware retrieval search.

``parse_time_range`` is the single entry point knowledgegraph__search uses to
turn its four optional LLM-facing date parameters (``created_after`` /
``created_before`` / ``modified_after`` / ``modified_before``) into the
epoch-ms ``time_range`` dict the graph provider layer already understands
(see ``IGraphDBProvider.get_accessible_virtual_record_ids`` and
``ArangoHTTPProvider._append_source_created_time_filters``).

Kept deliberately separate from ``app.utils.time_conversion``: those helpers
treat a timezone-naive ISO string as local/UTC silently, which is exactly
the ambiguity we want to reject here — a naive value from an LLM is a
strong signal it guessed a timezone rather than took one from the user.
"""
from __future__ import annotations

import calendar
import json
import logging
import re
from datetime import MINYEAR, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops import INVALID_CALL
from app.services.graph_db.common.utils import KH_DATES_RECORDS_ONLY
from app.utils.time_conversion import resolve_zone

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "agent_today_start",
    "date_bounds_error",
    "parse_iso_to_epoch_ms",
    "parse_time_range",
    "time_range_to_kh_filters",
    "upper_bounds_before_today",
]

logger = logging.getLogger(__name__)

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 5-minute grace window for clock skew between the caller and this server
# when rejecting a `created_after` that appears to be in the future.
_FUTURE_TIMESTAMP_GRACE_MS = 5 * 60 * 1000

_FIELD_LABELS = {
    "created_after": "created_after",
    "created_before": "created_before",
    "modified_after": "modified_after",
    "modified_before": "modified_before",
}

# Maps each LLM-facing parameter to its key in the epoch-ms dict the graph
# provider layer expects.
_TIME_RANGE_KEYS = {
    "created_after": "source_created_after_ms",
    "created_before": "source_created_before_ms",
    "modified_after": "source_updated_after_ms",
    "modified_before": "source_updated_before_ms",
}


def _error(message: str) -> str:
    return json.dumps({"status": "error", "message": message, "error_code": INVALID_CALL})


def _calendar_date(value: str, *, is_upper_bound: bool) -> datetime | None:
    """``YYYY-MM-DD`` at midnight UTC. A day past its month's end (models write
    "before 2026-02-29" for "before the end of February") is clamped to the
    month's last day for an upper bound and rolls over to the next month for a
    lower one; anything else that is not a real date is None."""
    year, month, day = (int(part) for part in value.split("-"))
    if year < MINYEAR or not 1 <= month <= 12 or not 1 <= day <= 31:
        return None
    first = datetime(year, month, 1, tzinfo=timezone.utc)
    last_day = calendar.monthrange(year, month)[1]
    if day <= last_day:
        return first.replace(day=day)
    if is_upper_bound:
        return first.replace(day=last_day)
    return first.replace(day=last_day) + timedelta(days=1)


def parse_iso_to_epoch_ms(
    value: str, *, is_upper_bound: bool, field_label: str, quote_value: bool = True
) -> tuple[int | None, str | None]:
    """Parse a single ISO 8601 date/datetime string to epoch milliseconds.

    ``YYYY-MM-DD`` resolves to start-of-day UTC for a lower bound and
    end-of-day UTC (23:59:59.999) for an upper bound, matching how a human
    reads "created before 2026-03-31" (inclusive of the whole day). A full
    ISO 8601 datetime is used exactly as given, but MUST carry a timezone
    offset — a naive datetime is rejected rather than silently assumed to
    be UTC, since that assumption is a common source of off-by-hours bugs
    when the caller actually meant the user's local timezone.

    ``quote_value=False`` leaves the rejected value out of the message, for
    callers whose message reaches a client that must not get its input back.

    Returns (epoch_ms, None) on success, (None, message) on failure.
    """
    shown = repr(value) if quote_value else "value"
    if _DATE_ONLY_RE.match(value):
        dt = _calendar_date(value, is_upper_bound=is_upper_bound)
        if dt is None:
            return None, f"{field_label}: invalid calendar date {shown}."
        if is_upper_bound:
            # Not "+1 day -1 ms": that overflows datetime on 9999-12-31.
            dt = dt.replace(hour=23, minute=59, second=59, microsecond=999_000)
        return int(dt.timestamp() * 1000), None

    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None, (
            f"{field_label}: {shown} is not a valid ISO 8601 date. "
            "Use 'YYYY-MM-DD' or a full datetime with a timezone offset "
            "(e.g. '2026-01-15T00:00:00Z')."
        )

    if dt.tzinfo is None:
        return None, (
            f"{field_label}: {shown} has no timezone. Use 'YYYY-MM-DD' or "
            "include a timezone offset (e.g. '2026-01-15T08:00:00-07:00' or "
            "'2026-01-15T00:00:00Z')."
        )

    return int(dt.timestamp() * 1000), None


def _validate_range(
    after_ms: int | None, before_ms: int | None, *, after_label: str, before_label: str
) -> str | None:
    if after_ms is not None and before_ms is not None and after_ms > before_ms:
        return _error(
            f"{after_label} must be on or before {before_label} — got an inverted range."
        )
    return None


def _validate_not_future(epoch_ms: int, *, field_label: str) -> str | None:
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if epoch_ms > now_ms + _FUTURE_TIMESTAMP_GRACE_MS:
        return _error(f"{field_label} cannot be in the future.")
    return None


def parse_time_range(
    *,
    created_after: str | None = None,
    created_before: str | None = None,
    modified_after: str | None = None,
    modified_before: str | None = None,
    quote_values: bool = True,
) -> tuple[dict[str, int] | None, str | None]:
    """Parse the four LLM-facing date parameters into a graph-provider time_range dict.

    Returns:
        (time_range_dict, None) — one or more of the four parameters was
            provided and parsed successfully. Dict keys present only for
            the bounds that were supplied: ``source_created_after_ms``,
            ``source_created_before_ms``, ``source_updated_after_ms``,
            ``source_updated_before_ms`` (all epoch milliseconds).
        (None, None) — every parameter was omitted, blank, or whitespace —
            caller should search without any time filter.
        (None, error_json) — a parameter failed validation; ``error_json``
            is a ready-to-return JSON string describing the problem.
    """
    raw = {
        "created_after": created_after,
        "created_before": created_before,
        "modified_after": modified_after,
        "modified_before": modified_before,
    }
    cleaned = {k: (v.strip() if isinstance(v, str) else v) for k, v in raw.items()}
    cleaned = {k: (v or None) for k, v in cleaned.items()}

    if not any(cleaned.values()):
        return None, None

    epoch_values: dict[str, int] = {}
    for field, value in cleaned.items():
        if value is None:
            continue
        is_upper_bound = field.endswith("_before")
        epoch_ms, error = parse_iso_to_epoch_ms(
            value, is_upper_bound=is_upper_bound, field_label=_FIELD_LABELS[field],
            quote_value=quote_values,
        )
        if error is not None:
            return None, _error(error)
        epoch_values[field] = epoch_ms

    range_error = _validate_range(
        epoch_values.get("created_after"),
        epoch_values.get("created_before"),
        after_label="created_after",
        before_label="created_before",
    )
    if range_error is not None:
        return None, range_error

    range_error = _validate_range(
        epoch_values.get("modified_after"),
        epoch_values.get("modified_before"),
        after_label="modified_after",
        before_label="modified_before",
    )
    if range_error is not None:
        return None, range_error

    for after_field in ("created_after", "modified_after"):
        if after_field in epoch_values:
            future_error = _validate_not_future(
                epoch_values[after_field], field_label=after_field
            )
            if future_error is not None:
                return None, future_error

    time_range = {
        _TIME_RANGE_KEYS[field]: epoch_ms for field, epoch_ms in epoch_values.items()
    }
    return time_range, None


# The parser names the assistant tool's parameters; HTTP requests carry the
# camelCase fields of the body.
REQUEST_FIELD_NAMES = {
    "created_after": "createdAfter",
    "created_before": "createdBefore",
    "modified_after": "modifiedAfter",
    "modified_before": "modifiedBefore",
}
_LABEL = "|".join(REQUEST_FIELD_NAMES)
# Only the parser's labels: the one that opens the message, and the second
# bound of "x must be on or before y". A rejected value quoted later in the
# message is left as the caller sent it.
_LEADING_LABEL = re.compile(rf"^({_LABEL})\b")
_RANGE_LABEL = re.compile(rf"^(\w+ must be on or before )({_LABEL})( — )")


def with_request_field_names(message: str) -> str:
    message = _LEADING_LABEL.sub(lambda m: REQUEST_FIELD_NAMES[m.group(1)], message)
    return _RANGE_LABEL.sub(
        lambda m: m.group(1) + REQUEST_FIELD_NAMES[m.group(2)] + m.group(3), message
    )


def date_bounds_error(
    created_after: str | None,
    created_before: str | None,
    modified_after: str | None,
    modified_before: str | None,
) -> str | None:
    """What is wrong with a request's four date fields, in the request's field
    names and without the rejected value; None when they are fine."""
    _, error = parse_time_range(
        created_after=created_after,
        created_before=created_before,
        modified_after=modified_after,
        modified_before=modified_before,
        quote_values=False,
    )
    if error is None:
        return None
    return with_request_field_names(
        json.loads(error).get("message", "Invalid date filter.")
    )


_LEADING_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?!\d)")


def agent_today_start(state: Mapping[str, Any], *, now: datetime | None = None) -> datetime:
    """Midnight of the day the agent is told it is, in the user's zone: the
    request's ``current_time`` (a naive value read in its ``timezone``), else
    the day a durable run was admitted, else this server's clock. UTC when the request has no known zone."""
    current_time, time_zone = state.get("current_time") or state.get("admitted_on"), state.get("timezone")
    zone = resolve_zone(time_zone.strip() if isinstance(time_zone, str) else None) or timezone.utc
    moment: datetime | None = None
    if isinstance(current_time, str) and current_time.strip():
        text = current_time.strip()
        try:
            moment = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
        except ValueError:
            # A date the client (or a caller that only knows the day) followed with words: "2026-11-29 (Sunday; ...)".
            try:
                moment = datetime.fromisoformat(text[:10]) if _LEADING_DATE.match(text) else None
            except ValueError:
                moment = None
    if moment is None:
        moment = now or datetime.now(timezone.utc)
    local = moment.replace(tzinfo=zone) if moment.tzinfo is None else moment.astimezone(zone)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def _reaches_today(value: str | None, today_start: datetime) -> bool:
    text = (value or "").strip()
    # A datetime is a cutoff someone chose ("before 2 PM today") and is kept.
    # A calendar date names the user's day, so it is compared as a day: its
    # UTC end-of-day reaches into the next local day east of UTC.
    return bool(_DATE_ONLY_RE.match(text)) and text >= today_start.date().isoformat()


def upper_bounds_before_today(
    today_start: datetime,
    *,
    created_after: str | None = None,
    created_before: str | None = None,
    modified_after: str | None = None,
    modified_before: str | None = None,
) -> tuple[str | None, str | None]:
    """``created_before`` and ``modified_before`` as an agent's search applies
    them: each None when it is a calendar date of the agent's today or later
    (``agent_today_start``).

    The model is told the current time and often writes that date as the
    upper bound of a search the question never limited in time. No record is
    created or modified after now, so such a bound can only drop records: the
    ones written today after the bound's UTC day ended, and, where the store
    holds records dated after the model's clock, every one of those. A date
    before today came from the question and is kept, and so is any datetime.
    Dates that do not parse are returned as given, so the search reports them
    as before.
    """
    _, error = parse_time_range(
        created_after=created_after,
        created_before=created_before,
        modified_after=modified_after,
        modified_before=modified_before,
    )
    if error is not None:
        return created_before, modified_before
    dropped = [
        label for label, value in (("created_before", created_before), ("modified_before", modified_before))
        if _reaches_today(value, today_start)
    ]
    if dropped:
        logger.info("time range: %s reaches the agent's today, not applied", ", ".join(dropped))
    return (
        None if "created_before" in dropped else created_before,
        None if "modified_before" in dropped else modified_before,
    )


def time_range_to_kh_filters(
    time_range: dict[str, int] | None,
) -> tuple[dict[str, int | None] | None, dict[str, int | None] | None]:
    """Bridge `parse_time_range()`'s epoch-ms dict (keyed by
    source_created_after_ms/source_created_before_ms/source_updated_after_ms/
    source_updated_before_ms — the shape knowledgegraph__search's retrieval
    path expects) to the `{"gte": ..., "lte": ...}` shape
    `KnowledgeHubService.get_nodes()` expects for its `created_at`/
    `updated_at` params. Reusing the same parser as search() (rather than a
    second, separate ISO-parsing implementation) means navigate() gets the
    exact same validation: rejecting timezone-naive datetimes, checking
    after <= before, and rejecting future created_after dates.
    """
    if not time_range:
        return None, None
    created_at: dict[str, int | None] | None = None
    if "source_created_after_ms" in time_range or "source_created_before_ms" in time_range:
        created_at = {
            "gte": time_range.get("source_created_after_ms"),
            "lte": time_range.get("source_created_before_ms"),
        }
    updated_at: dict[str, int | None] | None = None
    if "source_updated_after_ms" in time_range or "source_updated_before_ms" in time_range:
        updated_at = {
            "gte": time_range.get("source_updated_after_ms"),
            "lte": time_range.get("source_updated_before_ms"),
        }
    return created_at, updated_at


def records_only(
    created_at: dict[str, int | None] | None, updated_at: dict[str, int | None] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The listing's date windows held to records alone: apps, record groups and folders stay listed whatever their own
    dates, so an old folder holding records inside the dates can still be opened."""
    return tuple({**w, KH_DATES_RECORDS_ONLY: True} if w else w for w in (created_at, updated_at))  # type: ignore[return-value]
