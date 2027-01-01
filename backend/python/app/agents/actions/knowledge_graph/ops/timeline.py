"""knowledgegraph__search_timeline: what happened over a span of time, in date order.

A summary of a period ("what came up between March and May", "how did the
rollout go") needs material from every part of that period. One search returns
the top matches overall, and those bunch around the single best-matching
moment, so the answer covers that moment and misses the rest of the span.

This tool splits the span into at most ``MAX_PERIODS`` periods and runs the
same semantic search once per period, with that period as a hard date filter,
beside one plain search over the whole span. Each hit of the whole-span search
is filed under the period its record is dated in (or, with no source date, in
a bucket of its own), so the periods together hold at least what a plain search
finds, plus what it ranked too low to return. Without a start, the span reaches
back ``DEFAULT_LOOKBACK_DAYS`` from the end, or further to the earliest record
the whole-span search found; it is never narrowed to where the best matches
cluster.

Each period's best blocks are shown under its own heading, oldest period
first, within one search result's size (``DEFAULT_MAX_RESULT_CHARS``), so a
timeline costs about as much prompt as one search however long the span. Every
period with matches gets a third of the budget split evenly; the rest goes to
the periods where the whole-span search found the most.

Keyword (grep) matching is left out: it scans every stored record file, and
running it once per period would multiply the slowest step of a search.

The search API's ``timeline`` option runs the same search for API callers,
such as an agent over MCP (``timeline_search_response``).

A search bounded on one date over more than ``AUTO_TIMELINE_MIN_DAYS`` days
runs as a timeline without being asked (``auto_timeline_field``): through the
search API when the caller leaves ``timeline`` out, and through
knowledgegraph__search. Agents seldom choose the timeline themselves, and a
plain search over months answers a summary from one part of the span.

With date bounds, one plain search without them runs beside the period
searches, and its best matches written outside the span are listed after the
periods (``ops/outside_dates``): a write-up made after a span can be about it.

The deployment switch ``TIMELINE_SUMMARIES`` offers the tool and the API
option; it is on unless set to ``false``, and does not follow
``HIGH_ACCURACY_MODE``.
"""

from __future__ import annotations

import asyncio
import calendar
import dataclasses
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, cast

from app.agent_loop_lib.core.exceptions import RunAborted
from app.agent_loop_lib.hooks.middleware.builtin.budget_reduction import (
    DEFAULT_MAX_RESULT_CHARS,
)
from app.agents.actions.knowledge_graph.ops import INVALID_CALL
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    merge_filter_groups,
    remember_trail_groups,
)
from app.agents.actions.knowledge_graph.ops.entity_records import (
    resolve_entity_virtual_ids,
)
from app.agents.actions.knowledge_graph.ops.fetch import FETCH_RECORD_TOOL_NAME
from app.agents.actions.knowledge_graph.ops.outside_dates import (
    OUTSIDE_DATES_SEARCH_LIMIT,
    outside_bounds,
    outside_dates_for_model,
    outside_dates_pointer,
    pick_outside_dates,
    quietly,
    shown_ids,
    wants_outside_dates,
)
from app.agents.actions.knowledge_graph.ops.people_args import with_people_clauses
from app.agents.actions.knowledge_graph.ops.results import (
    _RECORD_NAME_RE,
    dedupe_append_final_results,
    dedupe_append_tool_records,
    result_text,
    search_result_summary,
    tool_output,
)
from app.agents.actions.knowledge_graph.ops.scope import (
    ids_by_turn_filters,
    search_scope,
)
from app.agents.actions.knowledge_graph.ops.search import (
    ENTITY_SCOPE_INCOMPLETE_MESSAGE,
    SELECTION_IS_THE_SCOPE_NOTE,
    names_the_whole_selection,
    normalize_source_ids,
    resolve_entity_filter_groups,
    resolve_record_scoped_entities,
    unknown_entity_ids_error,
    unresolved_entity_ids,
)
from app.agents.actions.knowledge_graph.ops.time_range import parse_time_range
from app.agents.actions.util.tool_summaries import bullet_list
from app.config.configuration_service import STORE_FAILURES
from app.harness.knowledge.caller import caller_user_id_of
from app.models.source_dates import (
    DATED_ONLY_TIME_RANGE_KEY,
    SOURCE_TIMESTAMP_ORIGIN_FIELD,
    is_kb_upload,
    upload_times_undated,
)
from app.modules.retrieval.context.hit_choice import choice_note
from app.modules.agents.qna.chat_state import (
    remember_record_ids,
    remember_shown_results,
)
from app.modules.retrieval.degraded_notice import STORAGE_INCOMPLETE_FLAG, STORAGE_INCOMPLETE_MESSAGE
from app.modules.retrieval.entity_permissions import EntityAccessError
from app.modules.retrieval.narrowing_chunks import lost_to_storage, storage_outage
from app.modules.retrieval.provenance import note_retrieved_by
from app.modules.retrieval.retrieved_review import (
    CallReview,
    RetrievedResults,
    ReviewAdmission,
    ReviewDeadline,
    dropped_result,
    keep_items,
    record_id_of,
    requery_chosen,
    review_call,
    review_deadline,
    reviewing,
    vrids_of,
    withheld_by,
)
from app.modules.retrieval.source_diversity import plain_ranking
from app.modules.retrieval.turn_filters import (
    TURN_TIME_RANGE_STATE_KEY,
    intersect_time_ranges,
    token_user_id_of,
    turn_record_filters,
)
from app.services.graph_db.dated_scope import shared_dated_scope
from app.services.graph_db.interface.graph_db_provider import STRICT_SCOPE_FILTER_KEY
from app.utils.env_utils import enabled_unless_off
from app.utils.error_class import error_text
from app.utils.record_access import knowledge_user_id_of

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.agent_loop_lib.core.messages import Part
    from app.agent_loop_lib.core.types import ToolResult
    from app.agent_loop_lib.tools.base import Tool
    from app.modules.agents.qna.chat_state import ChatState
    from app.modules.retrieval.context.hit_choice import HitChoice

logger = logging.getLogger(__name__)

TIMELINE_TOOL_NAME = "knowledgegraph__search_timeline"
TIMELINE_SUMMARIES_ENV_VAR = "TIMELINE_SUMMARIES"

MAX_PERIODS = 6
# Search hits asked for per period, and the units kept from them before the
# size cut. Small on purpose: each period shows a few compact extracts.
PERIOD_SEARCH_LIMIT = 10
MAX_UNITS_PER_PERIOD = 10
# Hits of the plain search over the whole span, which also finds the span when
# the caller gives no dates.
SPAN_SEARCH_LIMIT = 50
TIMELINE_RESULT_CHARS = DEFAULT_MAX_RESULT_CHARS

# The statuses knowledgegraph__search treats as a search that failed rather
# than one that found nothing (404 is "no accessible records": empty).
_FAILED_SEARCH_STATUS_CODES = frozenset({202, 422, 500, 503})

_DATE_FIELDS = {
    "created": ("created_after", "created_before", "source_created_after_ms",
                "source_created_before_ms", "sourceCreatedAtTimestamp"),
    "modified": ("modified_after", "modified_before", "source_updated_after_ms",
                 "source_updated_before_ms", "sourceLastModifiedTimestamp"),
}
# A span this short is cut into weeks rather than months.
_WEEKLY_SPAN_DAYS = 31
# A span longer than this runs as a timeline when the caller did not choose.
# The same as the cut into weeks, so an automatic timeline is always split into
# calendar months: a span within one month is usually a lookup bounded to it.
AUTO_TIMELINE_MIN_DAYS = _WEEKLY_SPAN_DAYS
# Without a start, how far back from the end a timeline reaches at least.
DEFAULT_LOOKBACK_DAYS = 365
_DAY_MS = 24 * 60 * 60 * 1000
_AUTO_NOTE = f"This date range covers more than {AUTO_TIMELINE_MIN_DAYS} days, so it was searched period by period."
_UPLOADS_NOTE = (
    " A knowledge-base upload is placed by what its upload gave it (its file's last-modified "
    "time, or else its upload time), not by a date it states."
)
_CONTENT_DATED_UPLOADS_NOTE = (
    " A knowledge-base upload is placed by a date its content states, or else by its file's "
    "last-modified time; one dated only by its upload time has no source date."
)


def timeline_summaries_enabled() -> bool:
    """On unless ``TIMELINE_SUMMARIES`` is ``false``, ``0``, ``no`` or ``off``.

    Unset or blank is on, so a Compose file that passes the variable through
    empty keeps the default.
    """
    return enabled_unless_off(TIMELINE_SUMMARIES_ENV_VAR)


def auto_timeline_field(time_range: dict[str, int] | None) -> str | None:
    """The date a search bounded by ``time_range`` runs as a timeline by when
    the caller did not choose, or None for a ranked search.

    That is the first of created and modified whose bounds have a start and
    cover more than ``AUTO_TIMELINE_MIN_DAYS`` days, counted in whole days as
    the periods are, with a missing or future end read as today. A range with
    only an end is unbounded, so it stays ranked. None while the switch is off.
    """
    if not time_range or not timeline_summaries_enabled():
        return None
    now = _now_ms()
    for date_field, (_, _, after_key, before_key, _) in _DATE_FIELDS.items():
        start_ms = time_range.get(after_key)
        if start_ms is None:
            continue
        end_ms = min(time_range.get(before_key, now), now)
        if end_ms >= start_ms and (_utc(end_ms).date() - _utc(start_ms).date()).days + 1 > AUTO_TIMELINE_MIN_DAYS:
            return date_field
    return None


def without_timeline_unless_enabled(tools: list[Tool]) -> list[Tool]:
    """The request's tools, minus the timeline tool while the switch is off."""
    if timeline_summaries_enabled():
        return tools
    return [tool for tool in tools if tool.name != TIMELINE_TOOL_NAME]


@dataclass(frozen=True)
class Period:
    start_ms: int
    end_ms: int
    """Inclusive."""
    label: str


def _utc(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _now_ms() -> int:
    return _ms(datetime.now(timezone.utc))


def _day(ms: int) -> str:
    return _utc(ms).strftime("%Y-%m-%d")


def _range_label(start_ms: int, end_ms: int) -> str:
    start, end = _day(start_ms), _day(end_ms)
    return start if start == end else f"{start} to {end}"


def _month_bounds(year: int, month: int) -> tuple[int, int]:
    first = datetime(year, month, 1, tzinfo=timezone.utc)
    last = first.replace(day=calendar.monthrange(year, month)[1], hour=23, minute=59, second=59,
                         microsecond=999_000)
    return _ms(first), _ms(last)


def plan_periods(start_ms: int, end_ms: int, *, max_periods: int = MAX_PERIODS) -> list[Period]:
    """Split ``[start_ms, end_ms]`` into at most ``max_periods`` periods.

    A span of up to a month is cut into weeks of whole days; a longer one into
    calendar months, consecutive months grouped evenly when there are more than
    ``max_periods``. The first and last periods are clipped to the span.
    """
    if end_ms < start_ms:
        start_ms, end_ms = end_ms, start_ms
    start, end = _utc(start_ms), _utc(end_ms)
    first_day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    days = (end.date() - start.date()).days + 1
    if days <= _WEEKLY_SPAN_DAYS:
        count = max(1, min(max_periods, -(-days // 7)))
        size, extra = divmod(days, count)
        periods: list[Period] = []
        offset = 0
        for index in range(count):
            length = size + (1 if index < extra else 0)
            lo = max(_ms(first_day + timedelta(days=offset)), start_ms)
            hi = min(_ms(first_day + timedelta(days=offset + length)) - 1, end_ms)
            periods.append(Period(lo, hi, _range_label(lo, hi)))
            offset += length
        return periods

    months: list[tuple[int, int]] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append((year, month))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)

    groups: list[list[tuple[int, int]]] = []
    size, extra = divmod(len(months), max_periods) if len(months) > max_periods else (1, 0)
    index = 0
    while index < len(months):
        take = size + (1 if len(groups) < extra else 0)
        groups.append(months[index:index + take])
        index += take

    periods = []
    for group in groups:
        lo = max(_month_bounds(*group[0])[0], start_ms)
        hi = min(_month_bounds(*group[-1])[1], end_ms)
        label = _range_label(lo, hi)
        if len(group) == 1:
            label = f"{_utc(lo).strftime('%B %Y')} ({label})"
        periods.append(Period(lo, hi, label))
    return periods


def record_date_ms(record: Any, date_field: str) -> int | None:  # noqa: ANN401
    """The source timestamp a timeline places ``record`` by, in epoch ms."""
    if not isinstance(record, dict):
        return None
    if record.get(SOURCE_TIMESTAMP_ORIGIN_FIELD) == "upload" and upload_times_undated():
        return None
    value = record.get(_DATE_FIELDS[date_field][4])
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return int(value)


def _is_upload(record: object) -> bool:
    doc = cast("dict[str, Any]", record) if isinstance(record, dict) else None
    return doc is not None and is_kb_upload(doc.get("connectorName"), doc.get("origin"))


def span_of(records: dict[str, Any], date_field: str) -> tuple[int, int] | None:
    dates = [d for record in records.values() if (d := record_date_ms(record, date_field)) is not None]
    return (min(dates), max(dates)) if dates else None


def _json(status: str, message: str, *, error_code: str | None = None) -> str:
    payload: dict[str, Any] = {"status": status, "message": message}
    if error_code:
        payload["error_code"] = error_code
    if status == "success":
        payload.update({"results": [], "result_count": 0})
    return json.dumps(payload)


@dataclass
class _Scope:
    filter_groups: dict[str, list[str]]
    entity_filter_groups: dict[str, list[str]]
    """Department/category/topic/language filters, kept apart so an empty
    timeline can retry without them, as knowledgegraph__search does."""
    controls: dict[str, Any]
    """``strictScope`` and the request's ``entityFilters``: set on the merged
    groups, never merged, since they are not lists of names."""
    virtual_record_ids: list[str] | None
    notes: list[str]

    def groups(self, *, with_entities: bool) -> dict[str, Any]:
        merged: dict[str, Any] = merge_filter_groups(
            self.filter_groups, self.entity_filter_groups if with_entities else None,
        )
        merged.update(self.controls)
        return merged


async def _resolve_scope(
    state: ChatState, source_ids: list[str] | None, entity_ids: list[str] | None,
    people: list[dict] | None = None,
) -> _Scope | str:
    """The same scope knowledgegraph__search would search, or an error result.

    One retrieval call per period covers every named source together; there is
    no per-source fan-out.
    """
    agent_filters = state.get("filters", {}) or {}
    # search_scope carries the turn's selection and the agent's or project's
    # allow-list, which the retrieval service turns into its access check.
    scope = search_scope(state).narrow_to(normalize_source_ids(source_ids))

    notes: list[str] = []
    if names_the_whole_selection(state, entity_ids):
        notes.append(SELECTION_IS_THE_SCOPE_NOTE)
        entity_ids = None
    requested = [e for e in dict.fromkeys(entity_ids or []) if e]
    unknown = unresolved_entity_ids(state, requested)
    if requested and len(unknown) == len(requested):
        return unknown_entity_ids_error(unknown)

    controls: dict[str, Any] = {}
    if agent_filters.get(STRICT_SCOPE_FILTER_KEY):
        controls[STRICT_SCOPE_FILTER_KEY] = True
    if agent_filters.get("entityFilters"):
        controls["entityFilters"] = agent_filters["entityFilters"]
    # The turn's people and types narrow every period's search.
    # The tool's own people (``ops/people_args``) hold with the turn's.
    controls.update(turn_record_filters(with_people_clauses(agent_filters, people)))

    if unknown:
        notes.append(f"Note: entity_ids {unknown} can scope nothing in this turn and were ignored.")
    virtual_record_ids: list[str] | None = None
    record_scoped = resolve_record_scoped_entities(state, entity_ids)
    if record_scoped:
        try:
            entity_scope = await resolve_entity_virtual_ids(state, record_scoped)
        except EntityAccessError:
            logger.warning("knowledgegraph__search_timeline: entity scoping failed", exc_info=True)
            return _json("error", "Could not scope the timeline to the requested entities — try again.")
        if not entity_scope.virtual_ids:
            incomplete = entity_scope.truncated or entity_scope.entities_skipped
            return _json(
                "success",
                ENTITY_SCOPE_INCOMPLETE_MESSAGE if incomplete
                else "No accessible records found for the requested entities.",
            )
        virtual_record_ids = entity_scope.virtual_ids
        if entity_scope.truncated or entity_scope.entities_skipped:
            notes.append(
                "Note: the requested record group has more records than one search can "
                "cover, so only part of it was searched."
            )
    return _Scope(
        filter_groups=scope.to_filter_groups(),
        entity_filter_groups=resolve_entity_filter_groups(state, entity_ids),
        controls=controls,
        virtual_record_ids=virtual_record_ids,
        notes=notes,
    )


@dataclass
class _PeriodHits:
    period: Period | None
    """None for the bucket of matches whose record has no source date."""
    results: list[dict[str, Any]]
    records: dict[str, Any]
    failed: bool = False
    incomplete: str | None = None
    """The retrieval's notice when this period's search reached only part of
    the index: an empty period then does not show nothing exists."""
    weight: int = 0
    """Records of the whole-span search filed here: where the matches are
    densest, the period gets more of the result."""

    @property
    def label(self) -> str:
        return self.period.label if self.period is not None else "No source date"


def _hit_key(hit: dict[str, Any]) -> tuple[Any, Any, Any]:
    metadata = hit.get("metadata") or {}
    vrid = hit.get("virtual_record_id") or metadata.get("virtualRecordId")
    block = hit.get("block_index", metadata.get("blockNum"))
    return vrid, block, hit.get("content") if block is None else None


def _add_whole_span_hits(
    hits: list[_PeriodHits], undated: _PeriodHits, whole: dict[str, Any], date_field: str,
) -> None:
    """File each hit of the whole-span search under the period its record is
    dated in, beside that period's own hits, or under ``undated``.

    The whole-span search is a plain search over the span, so the buckets
    together always hold at least what that search found; the per-period
    searches add what it ranked too low to return.
    """
    records = whole.get("virtual_to_record_map") or {}
    buckets = [*hits, undated]
    seen = [{_hit_key(hit) for hit in bucket.results} for bucket in buckets]
    placed: list[set[str]] = [set() for _ in buckets]
    for hit in whole.get("searchResults") or []:
        key = _hit_key(hit)
        date = record_date_ms(records.get(key[0]), date_field)
        index = len(hits)
        if date is not None:
            index = next(
                (i for i, h in enumerate(hits) if h.period.start_ms <= date <= h.period.end_ms), -1,
            )
            if index < 0:
                continue
        if key not in seen[index]:
            seen[index].add(key)
            buckets[index].results.append(hit)
        if key[0] in records:
            buckets[index].records.setdefault(key[0], records[key[0]])
        placed[index].add(key[0])
    for bucket, vrids in zip(buckets, placed):
        bucket.weight = len(vrids)


def _failed(result: Any, log: logging.Logger) -> bool:  # noqa: ANN401
    if isinstance(result, STORE_FAILURES):
        raise result  # no period can be searched: not a failed period
    if isinstance(result, BaseException):
        log.warning("knowledgegraph__search_timeline: a search failed: %s", result)
        return True
    return result is None or result.get("status_code", 200) in _FAILED_SEARCH_STATUS_CODES


@dataclass
class _Collected:
    hits: list[_PeriodHits]
    """The periods, oldest first, then the undated bucket when it has matches."""
    start_ms: int
    end_ms: int


async def _collect(
    search: Any,  # noqa: ANN401
    start_ms: int | None,
    end_ms: int | None,
    date_field: str,
    log: logging.Logger,
    *,
    period_limit: int = PERIOD_SEARCH_LIMIT,
    on_whole_span: Callable[[Any], None] | None = None,
) -> _Collected | str:
    """``_collect_searches``, with its dated searches sharing one permission walk.

    Every search here is bounded within the span the caller gave (a missing
    bound is open), so the graph walks what the user may reach once, for that
    span, and each search keeps the records in its own dates
    (``app.services.graph_db.dated_scope``).
    """
    after_key, before_key = _DATE_FIELDS[date_field][2:4]
    span = {key: bound for key, bound in ((after_key, start_ms), (before_key, end_ms)) if bound is not None}
    with shared_dated_scope(span):
        return await _collect_searches(
            search, start_ms, end_ms, date_field, log,
            period_limit=period_limit, on_whole_span=on_whole_span,
        )


async def _collect_searches(
    search: Any,  # noqa: ANN401
    start_ms: int | None,
    end_ms: int | None,
    date_field: str,
    log: logging.Logger,
    *,
    period_limit: int = PERIOD_SEARCH_LIMIT,
    on_whole_span: Callable[[Any], None] | None = None,
) -> _Collected | str:
    """Run the whole-span and per-period searches and file what they found.

    Without a start, the span is the ``DEFAULT_LOOKBACK_DAYS`` before the end,
    reaching further back to the earliest dated record the whole-span search found.
    It is never narrowed to where the best matches are: they bunch around one
    moment, which is what a timeline has to get past. With no end either, that
    search has no date filter, so a match whose record has no source date is
    still found (and listed apart). ``period_limit`` is the hits asked for in
    each period. ``on_whole_span``, when given, receives what the whole-span
    search returned (or raised).
    """
    after_key, before_key = _DATE_FIELDS[date_field][2:4]
    # A record with no date of its own belongs to no period; the whole-span search
    # still finds it and lists it apart.
    dated = {DATED_ONLY_TIME_RANGE_KEY: 1}

    def period_searches(periods: list[Period]) -> list[Any]:
        return [search({after_key: p.start_ms, before_key: p.end_ms, **dated}, period_limit) for p in periods]

    if start_ms is None:
        bounds = {before_key: end_ms} if end_ms is not None else None
        searches = [search(bounds, SPAN_SEARCH_LIMIT)]
        # With content dates on, every upload dated only by its upload matches an
        # end alone and could crowd out the dated hits that place the span, so a
        # dated-only search beside it places the span instead.
        if bounds is not None and upload_times_undated():
            searches.append(search({**bounds, **dated}, SPAN_SEARCH_LIMIT))
        # A failed search is a result here, as in the gather below: the periods still run.
        whole, *dated_whole = await asyncio.gather(*searches, return_exceptions=True)
        whole_failed = _failed(whole, log)
        if on_whole_span is not None:
            on_whole_span(whole)
        end_ms = end_ms if end_ms is not None else _now_ms()
        start_ms = end_ms - DEFAULT_LOOKBACK_DAYS * _DAY_MS
        placing = dated_whole[0] if dated_whole else whole
        placing_failed = _failed(placing, log) if dated_whole else whole_failed
        span = None if placing_failed else span_of(placing.get("virtual_to_record_map") or {}, date_field)
        if span is not None:
            start_ms = min(start_ms, span[0])
        periods = plan_periods(start_ms, end_ms)
        per_period = await asyncio.gather(*period_searches(periods), return_exceptions=True)
    else:
        end_ms = end_ms if end_ms is not None else _now_ms()
        periods = plan_periods(start_ms, end_ms)
        whole, *per_period = await asyncio.gather(
            search({after_key: start_ms, before_key: end_ms}, SPAN_SEARCH_LIMIT),
            *period_searches(periods),
            return_exceptions=True,
        )
        whole_failed = _failed(whole, log)
        if on_whole_span is not None:
            on_whole_span(whole)
    log.info(
        "knowledgegraph__search_timeline: periods=%d field=%s", len(periods), date_field,
    )

    hits = [
        _PeriodHits(period, [], {}, failed=True) if _failed(result, log)
        else _PeriodHits(period, list(result.get("searchResults") or []),
                         dict(result.get("virtual_to_record_map") or {}),
                         incomplete=result.get("searchIncomplete") or None)
        for period, result in zip(periods, per_period)
    ]
    undated = _PeriodHits(None, [], {})
    if not whole_failed:
        _add_whole_span_hits(hits, undated, whole, date_field)
    if whole_failed and all(h.failed for h in hits):
        return _json("error", "The timeline searches failed. Try again, or use knowledgegraph__search.")
    return _Collected([*hits, undated] if undated.results else hits, start_ms, end_ms)


async def _review_timeline(
    state: ChatState,
    call_id: str,
    admissions: list[Any],
    collected: _Collected,
    picked: list[Any],
    deadline: ReviewDeadline,
    *,
    date_field: str,
    span: dict[str, int],
    narrowing: list[str] | None,
    requery: Callable[[list[str]], Awaitable[tuple[list[dict[str, Any]], dict[str, Any]]]],
) -> tuple[_Collected, list[Any], str | None, str | None, frozenset[str]]:
    """``collected`` and the matches outside the dates (``picked``) after the review, before anything of them is
    rendered or remembered: the records it keeps in every period and in the list, the copy it chose to cite and
    the hits of the narrowed second search it asked for, filed by their record's date as the whole-span search's
    are; a match outside the dates whose chosen copy is dated inside ``span`` moves into the timeline with its hits.
    Returns them with the notice to show, the notice standing for the whole call when a strict request's review
    failed, and the virtual record ids the review left out (``withheld_by``), which no kept record's header names."""
    buckets = collected.hits
    records: dict[str, Any] = {}
    for bucket in buckets:
        for vrid, record in bucket.records.items():
            records.setdefault(vrid, record)
    cited = {vrid: rid for vrid, record in records.items() if (rid := record_id_of(record))}
    review = await review_call(
        state, call_id,
        RetrievedResults(
            ranked=vrids_of(hit for bucket in buckets for hit in bucket.results),
            outside_dates=vrids_of(picked, key=lambda o: o.virtual_record_id),
            admission=ReviewAdmission(admissions, cited), cited=cited,
        ),
        deadline,
        records=records,
    )
    if review.dropped:
        return collected, picked, None, dropped_result(review), frozenset()
    if review.keep is None and not review.cite_docs and not review.requery_vrids:
        return collected, picked, None, None, frozenset()
    again = await requery_chosen(state, call_id, review, requery, narrowing=narrowing)
    withheld = withheld_by(
        review, (*vrids_of(hit for bucket in buckets for hit in bucket.results), *vrids_of(picked, key=lambda o: o.virtual_record_id)),
        again,
    )
    # The copy either review chose is cited in every period that holds the record, not only where it was found.
    chosen = {**review.cite_docs, **again.cited}
    kept = [
        dataclasses.replace(
            bucket, results=keep_items(review, bucket.results),
            records={vrid: chosen.get(vrid, record) for vrid, record in bucket.records.items() if review.keeps(vrid)},
        )
        for bucket in buckets
    ]
    # Copies of a record can carry different dates: a hit whose cited copy is dated outside its period is filed again.
    moved_hits: list[dict[str, Any]] = []
    moved_records: dict[str, Any] = {}
    for bucket in kept:
        for vrid, doc in chosen.items():
            if vrid not in bucket.records:
                continue
            date, period = record_date_ms(doc, date_field), bucket.period
            if (date is None and period is None) or (
                date is not None and period is not None and period.start_ms <= date <= period.end_ms
            ):
                continue
            moved_records[vrid] = bucket.records.pop(vrid)
            moved_hits += [hit for hit in bucket.results if _hit_key(hit)[0] == vrid]
            bucket.results = [hit for hit in bucket.results if _hit_key(hit)[0] != vrid]
    kept = [bucket for bucket in kept if bucket.period is not None or bucket.results]
    outside: list[Any] = []
    for o in keep_items(review, picked, key=lambda o: o.virtual_record_id):
        doc = chosen.get(o.virtual_record_id)
        if doc is None:
            outside.append(o)
        elif outside_bounds(doc, span):
            outside.append(dataclasses.replace(o, record=doc, record_id=record_id_of(doc) or o.record_id))
        else:
            moved_records[o.virtual_record_id] = doc
            moved_hits += o.hits
    picked = outside
    if again.hits or moved_hits:
        periodic = [b for b in kept if b.period is not None]
        undated = next((b for b in kept if b.period is None), None) or _PeriodHits(None, [], {})
        weights = {id(b): b.weight for b in kept}
        had_undated = any(b is undated for b in kept)
        _add_whole_span_hits(
            periodic, undated,
            {"searchResults": [*moved_hits, *again.hits], "virtual_to_record_map": {**again.records, **moved_records}},
            date_field,
        )
        for bucket in (*periodic, undated):
            bucket.weight += weights.get(id(bucket), 0)
        if not had_undated and undated.results:
            kept.append(undated)
    return dataclasses.replace(collected, hits=kept), picked, again.notice, None, withheld


async def execute_timeline_search(
    state: ChatState | None,
    query: str | None,
    *,
    start: str | None = None,
    end: str | None = None,
    date_field: str | None = None,
    source_ids: list[str] | None = None,
    entity_ids: list[str] | None = None,
    note: str | None = None,
    people: list[dict] | None = None,
) -> str | list[Part]:
    if not query or not query.strip():
        return _json("error", "No search query provided", error_code=INVALID_CALL)
    if not state:
        return _json("error", "Tool state not initialized")
    date_field = (date_field or "created").strip().lower()
    if date_field not in _DATE_FIELDS:
        return _json("error", "date_field must be 'created' or 'modified'.", error_code=INVALID_CALL)
    after_arg, before_arg, after_key, before_key, _ = _DATE_FIELDS[date_field]

    bounds, bounds_error = parse_time_range(**{after_arg: start, before_arg: end})
    if bounds_error is not None:
        return bounds_error.replace(after_arg, "start").replace(before_arg, "end")
    start_ms = (bounds or {}).get(after_key)
    end_ms = (bounds or {}).get(before_key)
    if end_ms is not None:
        end_ms = min(end_ms, _now_ms())
    if start_ms is not None and end_ms is not None and start_ms > end_ms:
        return _json("error", "start must be on or before end — got an inverted range.", error_code=INVALID_CALL)
    # The turn's dates hold the span too: its periods are planned inside them, and every search below keeps them.
    turn_time_range = state.get(TURN_TIME_RANGE_STATE_KEY) or None
    turn_bounds = intersect_time_ranges(turn_time_range, {after_key: start_ms, before_key: end_ms}) or {}
    start_ms, end_ms = turn_bounds.get(after_key), turn_bounds.get(before_key)
    if start_ms is not None and end_ms is not None and start_ms > end_ms:
        return _json("success", "No results found: this span lies outside the dates this conversation is filtered to.")

    log = state.get("logger", logger)
    retrieval_service = state.get("retrieval_service")
    if not retrieval_service or not state.get("graph_provider"):
        return _json("error", "Retrieval services not available")

    outside_task: asyncio.Task[Any] | None = None
    try:
        scope = await _resolve_scope(state, source_ids, entity_ids, people)
        if isinstance(scope, str):
            return scope

        review_call_id = uuid.uuid4().hex
        review_admissions: list[Any] | None = [] if reviewing(state) else None

        def searcher(filter_groups: dict[str, Any], vrids: list[str] | None = None) -> Any:  # noqa: ANN401
            async def search(time_range: dict[str, int] | None, limit: int) -> dict[str, Any] | None:
                return await retrieval_service.search_with_filters(
                    queries=[query],
                    org_id=state.get("org_id", ""),
                    user_id=knowledge_user_id_of(state),
                    limit=limit,
                    filter_groups=filter_groups,
                    time_range=intersect_time_ranges(turn_time_range, time_range),
                    virtual_record_ids_from_tool=scope.virtual_record_ids if vrids is None else vrids,
                    caller_user_id=caller_user_id_of(state.get("user_info")),
                    people_self_user_id=token_user_id_of(state),
                    **({"code_vector_scope": code_scope} if (code_scope := state.get("code_vector_scope")) else {}),
                    **({} if review_admissions is None else {"admission_sink": review_admissions}),
                )
            return search

        with_entities = bool(scope.entity_filter_groups)
        search = searcher(scope.groups(with_entities=with_entities))
        net = bool(bounds) and wants_outside_dates(bounds)
        if net:
            # One plain search without dates beside the timeline's, for the
            # write-ups made outside the span (ops/outside_dates).
            outside_task = asyncio.create_task(quietly(search(None, OUTSIDE_DATES_SEARCH_LIMIT), log))
        collected = await _collect(search, start_ms, end_ms, date_field, log)
        entities_dropped = False
        notes = [*([note] if note else []), *scope.notes]
        if with_entities and isinstance(collected, _Collected) and not any(h.results for h in collected.hits):
            # Entity filters are a hard AND at the graph layer; a missing edge
            # empties the scope although matching records exist.
            unfiltered = searcher(scope.groups(with_entities=False))
            retried = await _collect(unfiltered, start_ms, end_ms, date_field, log)
            if isinstance(retried, _Collected) and any(h.results for h in retried.hits):
                collected = retried
                entities_dropped = True
                if net:
                    # The search without dates follows the results shown.
                    if outside_task is not None and not outside_task.done():
                        outside_task.cancel()
                    outside_task = asyncio.create_task(
                        quietly(unfiltered(None, OUTSIDE_DATES_SEARCH_LIMIT), log),
                    )
                notes.append(
                    "Note: nothing matched inside the requested department/category/topic/"
                    "language, so these results are NOT limited to it."
                )
        if isinstance(collected, str):
            return collected
        outside_text = ""
        outside_count = 0
        picked: list[Any] = []
        if outside_task is not None and bounds:
            shown_virtual_ids, shown_record_ids = shown_ids(
                [hit for h in collected.hits for hit in h.results],
                {vrid: record for h in collected.hits for vrid, record in h.records.items()},
            )
            picked = pick_outside_dates(
                await outside_task, bounds,
                shown_virtual_ids=shown_virtual_ids, shown_record_ids=shown_record_ids,
            )
        review_notice_text: str | None = None
        review_withheld: frozenset[str] = frozenset()
        if review_admissions is not None:
            # Everything the call found is known now: the review answers by this moment plus its budget.
            deadline = review_deadline(state)
            after_key, before_key = _DATE_FIELDS[date_field][2:4]
            span = {after_key: collected.start_ms, before_key: collected.end_ms}
            requery_with_entities = with_entities and not entities_dropped

            async def _requery(vrids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
                again = await searcher(scope.groups(with_entities=requery_with_entities), vrids)(span, SPAN_SEARCH_LIMIT)
                if _failed(again, log) or again is None:
                    raise RuntimeError("the narrowed search failed")
                return list(again.get("searchResults") or []), dict(again.get("virtual_to_record_map") or {})

            collected, picked, review_notice_text, dropped, review_withheld = await _review_timeline(
                state, review_call_id, review_admissions, collected, picked, deadline,
                date_field=date_field, span=span, narrowing=scope.virtual_record_ids, requery=_requery,
            )
            if dropped is not None:
                return dropped
            if review_notice_text and not any(h.results for h in collected.hits) and not picked:
                return dropped_result(CallReview(notice=review_notice_text))
            if review_notice_text:
                notes.append(review_notice_text)
        # After the review: what the review kept, re-searched or chose to cite passes the choice like any match.
        choice = await _choose(state, collected.hits)
        if outside_task is not None and bounds:
            if choice is not None:
                kept = await choice.beside({record.record_id for record in picked})
                picked = [record for record in picked if kept is None or record.record_id in kept]
            outside_text = outside_dates_for_model(state, picked, FETCH_RECORD_TOOL_NAME)
            outside_count = len(picked)
        if not any(h.results for h in collected.hits):
            message = "No results found in any period."
            if any(h.failed or h.incomplete for h in collected.hits):
                message += (
                    " Some periods could not be searched in full, so this does not show the "
                    "information is missing."
                )
            message += (
                " Before concluding it does not exist, search with knowledgegraph__search and no "
                "date filters: a record's source date may fall outside this span."
            )
            return _json("success", " ".join([message, *notes]) + outside_text + choice_note(choice))
        if start_ms is None:
            notes.append(
                f"No start was given, so this covers {_day(collected.start_ms)} on: a year before the "
                "end, or the earliest of the best matches if that is older. Pass start to look further back."
            )
        if outside_text:
            notes.append(outside_dates_pointer(outside_count).strip())
        return await _render_timeline(
            state, query, date_field, "".join(f"{n}\n" for n in notes), collected,
            tail=outside_text + choice_note(choice), choice=choice, withheld=review_withheld,
        )
    except STORE_FAILURES as exc:
        raise RunAborted("The settings the search needs can't be read") from exc
    except Exception as exc:
        log.error("knowledgegraph__search_timeline error: %s", error_text(exc), exc_info=True)
        return _json("error", f"Timeline search error: {exc}")
    finally:
        if outside_task is not None and not outside_task.done():
            outside_task.cancel()


async def automatic_timeline_search(
    state: ChatState | None,
    query: str | None,
    *,
    created_after: str | None = None,
    created_before: str | None = None,
    modified_after: str | None = None,
    modified_before: str | None = None,
    source_ids: list[str] | None = None,
    entity_ids: list[str] | None = None,
    people: list[dict] | None = None,
) -> str | list[Part] | None:
    """knowledgegraph__search as this tool's search when its dates are bounds
    on one date over a span ``auto_timeline_field`` picks, or None for the
    ranked search. Bad dates are None too; the ranked search reports them."""
    time_range, error = parse_time_range(
        created_after=created_after, created_before=created_before,
        modified_after=modified_after, modified_before=modified_before,
    )
    date_field = None if error is not None else auto_timeline_field(time_range)
    if date_field is None:
        return None
    other = "modified" if date_field == "created" else "created"
    # This tool bounds only the date it places records by.
    if any(key in (time_range or {}) for key in _DATE_FIELDS[other][2:4]):
        return None
    after_arg, before_arg = _DATE_FIELDS[date_field][:2]
    bounds = {"created_after": created_after, "created_before": created_before,
              "modified_after": modified_after, "modified_before": modified_before}
    return await execute_timeline_search(
        state, query,
        start=bounds[after_arg], end=bounds[before_arg], date_field=date_field,
        source_ids=source_ids, entity_ids=entity_ids, people=people,
        note=(
            f"Note: {_AUTO_NOTE} For one ranked search instead, keep the dates to "
            f"{AUTO_TIMELINE_MIN_DAYS} days or less."
        ),
    )


_SCOPE_NOT_READY_STATUS = "code_vector_scope_not_ready"      # ``Status.CODE_VECTOR_SCOPE_NOT_READY``: the search API's refusal of a scope still being prepared


async def timeline_search_response(
    search: Callable[[dict[str, int] | None, int], Awaitable[dict[str, Any] | None]],
    *,
    start_ms: int | None,
    end_ms: int | None,
    date_field: str,
    period_limit: int = PERIOD_SEARCH_LIMIT,
    automatic: bool = False,
    log: logging.Logger = logger,
) -> dict[str, Any] | None:
    """The search API's ``timeline`` option: this tool's period-by-period
    search, returned in the search API's own response shape.

    ``search(time_range, limit)`` runs one search of the caller's query with
    the caller's filters, adding ``time_range`` (this module's
    ``source_*_ms`` keys, or None) to any other bounds it has. The caller
    supplies it, so permissions and filters are exactly those of a plain
    search. The periods, the whole-span search and the filing of its hits
    are ``_collect``'s, as for the assistant's tool.

    ``searchResults`` come period by period, oldest first, and by record date
    within a period; each hit carries ``timelinePeriod``, its index in
    ``timeline.periods``. When nothing was found and no search succeeded,
    a failure (a refused filter, an index that is down) is returned in
    preference to "no accessible records": the whole-span search's first,
    then any period's. Otherwise the whole-span search's own response, as a
    plain search would have returned it. None when every search raised and
    none failed with a response. ``automatic`` is a timeline the caller did
    not ask for, which ``timeline.automatic`` and a note say.
    """
    if end_ms is not None:
        end_ms = min(end_ms, _now_ms())
    responses: list[dict[str, Any]] = []

    async def recorded(time_range: dict[str, int] | None, limit: int) -> dict[str, Any] | None:
        result = await search(time_range, limit)
        if isinstance(result, dict):
            responses.append(result)
        return result

    whole: list[Any] = []
    # The matches come back in date order, so a varied first page has no
    # place here: each period keeps the plain ranking.
    with plain_ranking():
        collected = await _collect(
            recorded, start_ms, end_ms, date_field, log,
            period_limit=period_limit, on_whole_span=whole.append,
        )
    span_answer = whole[0] if whole and isinstance(whole[0], dict) else None
    # A code-summary scope that is not ready is refused for the request, as a plain search refuses it, whichever periods happened to run
    # before the marker was set and whatever the others found: a timeline of mixed periods would be an answer in part.
    refused = next((r for r in responses if r.get("status") == _SCOPE_NOT_READY_STATUS), None)
    if refused is not None:
        return refused
    found = isinstance(collected, _Collected) and any(h.results for h in collected.hits)
    if not found and not any(r.get("status_code", 200) == 200 for r in responses):
        # A failure wins over "no accessible records": a 404 from any search
        # is a negative only while every search ran. The whole-span search's
        # failure first, being the plain search over the span; then any
        # period's, whichever finished first. With no failure, the whole-span
        # search's own answer, as a plain search would have given it.
        def hard(r: dict[str, Any] | None) -> bool:
            return r is not None and r.get("status_code") in _FAILED_SEARCH_STATUS_CODES

        failure = span_answer if hard(span_answer) else next(filter(hard, responses), None)
        return failure or span_answer
    if isinstance(collected, str):
        return None
    # The whole-span search alone covers records with no source date and,
    # with no start, those before the year a timeline reaches back; if it
    # failed or reached part of the index, empty periods are not a negative.
    whole_partial = span_answer is None or _failed(span_answer, log) or bool(span_answer.get("searchIncomplete"))
    return _api_response(
        collected, responses, date_field,
        start_given=start_ms is not None, whole_partial=whole_partial, automatic=automatic,
    )


def _api_response(
    collected: _Collected,
    responses: list[dict[str, Any]],
    date_field: str,
    *,
    start_given: bool,
    whole_partial: bool = False,
    automatic: bool = False,
) -> dict[str, Any]:
    search_results: list[dict[str, Any]] = []
    record_map: dict[str, Any] = {}
    record_ids: set[str] = set()
    periods: list[dict[str, Any]] = []
    for index, bucket in enumerate(collected.hits):
        ordered = sorted(
            bucket.results,
            key=lambda hit, records=bucket.records: (
                record_date_ms(records.get(_hit_key(hit)[0]), date_field) or 0
            ),
        )
        in_period: set[str] = set()
        for hit in ordered:
            search_results.append({**hit, "timelinePeriod": index})
            record_id = (hit.get("metadata") or {}).get("recordId")
            if isinstance(record_id, str) and record_id:
                in_period.add(record_id)
        record_ids |= in_period
        record_map.update(bucket.records)
        period: dict[str, Any] = {
            "label": bucket.label,
            "start": _day(bucket.period.start_ms) if bucket.period else None,
            "end": _day(bucket.period.end_ms) if bucket.period else None,
            "records": len(in_period),
            "matches": len(ordered),
        }
        if bucket.failed:
            period["searchFailed"] = True
        if bucket.incomplete:
            period["searchIncomplete"] = bucket.incomplete
        periods.append(period)

    records: dict[str, Any] = {}
    omitted: dict[str, int] = {}
    incomplete: str | None = None
    for response in responses:
        for record in response.get("records") or []:
            key = record.get("_key") if isinstance(record, dict) else None
            if key in record_ids and key not in records:
                records[key] = record
        for record_id, count in (response.get("omittedPassages") or {}).items():
            if record_id in record_ids and isinstance(count, int):
                omitted[record_id] = max(omitted.get(record_id, 0), count)
        incomplete = incomplete or response.get("searchIncomplete") or None

    notes: list[str] = []
    if automatic:
        notes.append(f'{_AUTO_NOTE} Send timeline "off" for one ranked search of the whole range.')
    caveat = None
    if not search_results and (whole_partial or any(h.failed or h.incomplete for h in collected.hits)):
        caveat = (
            "Some periods could not be searched in full, so finding nothing does not "
            "show the information is missing."
        )
        notes.append(caveat)
    if not start_given:
        notes.append(
            f"No start date was given, so this covers {_day(collected.start_ms)} on: a year "
            "before the end, or the earliest of the best matches if that is older."
        )
    message = (
        "Query processed successfully. Relevant records retrieved." if search_results
        else " ".join(filter(None, ["No results found in any period.", caveat]))
    )
    if any(lost_to_storage(r) for r in responses):
        message = STORAGE_INCOMPLETE_MESSAGE if search_results else f"{STORAGE_INCOMPLETE_MESSAGE} {message}"
    payload: dict[str, Any] = {
        "searchResults": search_results,
        "records": list(records.values()),
        "status": "success",
        "status_code": 200,
        "message": message,
        "virtual_to_record_map": record_map,
        "timeline": {
            "dateField": date_field,
            "automatic": automatic,
            "start": _day(collected.start_ms),
            "end": _day(collected.end_ms),
            "periods": periods,
            "notes": notes,
        },
    }
    if omitted:
        payload["omittedPassages"] = omitted
    if incomplete:
        payload["searchIncomplete"] = incomplete
    if any(lost_to_storage(r) for r in responses):
        payload[STORAGE_INCOMPLETE_FLAG] = True
        if not search_results:
            # Nothing readable in any period, and storage lost some of it: an outage, not "no results".
            return storage_outage(payload)
    return payload


_NOT_SEARCHED = "This period's own search failed."


def _too_long_note(vrids: list[str], records: dict[str, Any], named: dict[str, str]) -> str:
    """Names the records whose best match was too long to show, so the model
    can read them; adds them to ``named``."""
    lines = []
    for vrid in vrids:
        record = records.get(vrid)
        if not isinstance(record, dict):
            continue
        record_id = str(record.get("id") or record.get("_key") or "")
        name = str(record.get("record_name") or record.get("recordName") or "")
        if not record_id:
            continue
        named[record_id] = name
        lines.append(f"- {name} (Record ID: {record_id})")
    if not lines:
        return ""
    return (
        f"Also matched, too long to show here; read with {FETCH_RECORD_TOOL_NAME} if it matters:\n"
        + "\n".join(lines) + "\n"
    )


def _shares(budget: int, weights: list[int | None]) -> list[int]:
    """Characters for each period; ``None`` for a period with nothing to show.

    A third of the budget is split evenly between the periods that have
    something, so a quiet period still shows its best match; the rest goes by
    weight, so the period where the matches are densest shows the most.
    """
    shown = [w for w in weights if w is not None]
    if not shown:
        return [0 for _ in weights]
    floor = budget // (3 * len(shown))
    rest = max(budget - floor * len(shown), 0)
    total = sum(shown)
    return [
        0 if w is None else floor + (rest * w // total if total else rest // len(shown))
        for w in weights
    ]


def _footer(date_field: str) -> str:
    after_arg, before_arg = _DATE_FIELDS[date_field][:2]
    return (
        "\n\nAnswer period by period in date order, and cite each fact from the blocks under "
        "its period. A period with no blocks may only mean nothing matched this query: before "
        "saying nothing happened then, search it with knowledgegraph__search and "
        f"{after_arg}/{before_arg}."
    )


@dataclass
class _Shown:
    """What a timeline put in front of the model, for the citation pipeline."""

    sections: list[str] = field(default_factory=list)
    units: list[dict[str, Any]] = field(default_factory=list)
    records: dict[str, Any] = field(default_factory=dict)
    named: dict[str, str] = field(default_factory=dict)
    images: list[dict[str, Any]] = field(default_factory=list)


def _status_line(period_hits: _PeriodHits, has_matches: bool) -> str:  # noqa: FBT001
    if not has_matches:
        if period_hits.failed:
            return f"{_NOT_SEARCHED} Search it again before drawing conclusions about it.\n"
        if period_hits.incomplete:
            return (
                f"No matches, but {period_hits.incomplete} Search it again before drawing "
                "conclusions about it.\n"
            )
        return "No matching records.\n"
    if period_hits.failed:
        return f"{_NOT_SEARCHED} These are its matches from the search of the whole span.\n"
    if period_hits.incomplete:
        return f"Note: {period_hits.incomplete} A record missing here may still exist.\n"
    return ""


async def _render_timeline(
    state: ChatState, query: str, date_field: str, notes: str, collected: _Collected,
    *, tail: str = "", choice: HitChoice | None = None, withheld: frozenset[str] = frozenset(),
) -> str | list[Part]:
    """The periods' best blocks within one search result's size; ``tail``,
    sized in, closes it."""
    from app.modules.retrieval.context.renderer import KnowledgeRenderer
    from app.utils.chat_helpers import (
        CitationRefMapper,
        ImageBudget,
        get_record_id_shortener_if_enabled,
    )
    from app.utils.image_admission import admission_from_state

    hits = collected.hits
    contexts = await _build_contexts(state, hits, choice, withheld)
    for period_hits, context in zip(hits, contexts):
        if context is not None and context.storage_incomplete and not period_hits.incomplete:
            # Found by the search, but not readable for the answer: the period is neither empty nor whole.
            period_hits.incomplete = STORAGE_INCOMPLETE_MESSAGE
    ref_mapper = state.get("citation_ref_mapper")
    if not isinstance(ref_mapper, CitationRefMapper):
        ref_mapper = CitationRefMapper()
    image_budget = state.get("image_budget")
    if not isinstance(image_budget, ImageBudget):
        image_budget = state["image_budget"] = ImageBudget()
    image_admission = admission_from_state(state)
    shortener = get_record_id_shortener_if_enabled(state)

    dated = sum(1 for h in hits if h.period is not None)
    placed_by = "created" if date_field == "created" else "last modified"
    undated_note = (
        " Matches whose record has no source date come last." if dated < len(hits) else ""
    )
    uploads_note = "" if not any(_is_upload(record) for h in hits for record in h.records.values()) else (
        _CONTENT_DATED_UPLOADS_NOTE if upload_times_undated() else _UPLOADS_NOTE
    )
    header = (
        f'Timeline for "{query}": {dated} period{"s" if dated != 1 else ""} from '
        f"{_day(collected.start_ms)} to {_day(collected.end_ms)}, oldest first. Records are placed by "
        f"the date they were {placed_by} at their source.{uploads_note}{undated_note} Each period "
        "shows its best-matching blocks: a sample, not every record.\n"
        f"{notes}"
    )
    footer = _footer(date_field)
    has_matches = [context is not None and bool(context.ranked) for context in contexts]
    headings = [f"\n### {h.label}\n" for h in hits]
    status = [_status_line(h, matched) for h, matched in zip(hits, has_matches)]
    budget = (
        TIMELINE_RESULT_CHARS - len(header) - len(footer) - len(tail)
        - sum(map(len, headings)) - sum(map(len, status))
    )
    shares = _shares(budget, [h.weight if matched else None for h, matched in zip(hits, has_matches)])

    shown = _Shown(sections=[header])
    # Negative after a period overspends, so later periods give it back
    # instead of the size cap cutting the newest period and the footer.
    carry = 0
    for heading, line, period_hits, context, period_share in zip(headings, status, hits, contexts, shares):
        shown.sections.append(heading + line)
        if context is None or not context.ranked:
            continue
        share = period_share + carry
        renderer = KnowledgeRenderer(
            context.virtual_record_id_to_result,
            ref_mapper=ref_mapper,
            is_multimodal_llm=bool(state.get("is_multimodal_llm", False)),
            by_relevance=False,
            record_id_shortener=shortener,
            image_budget=image_budget,
            image_admission=image_admission,
        )
        used = _render_period(renderer, context, period_hits, date_field, max(share, 0), shown, shortener)
        carry = share - used
    shown.sections.append(footer + tail)

    state["citation_ref_mapper"] = ref_mapper
    _remember_shown(state, shown)
    return tool_output("".join(shown.sections), shown.images, state)


async def _choose(state: ChatState, hits: list[_PeriodHits]) -> HitChoice | None:
    """The chat extension's choice for the timeline, with what it doesn't show left out of ``hits``. Each period was a search of
    its own, so the best match of every period is one of the best."""
    from app.modules.agents.chat_extension import get_chat_extension
    from app.modules.retrieval.context.hit_choice import hit_records, hit_vrid

    choice = get_chat_extension().hit_choice(state)
    if choice is None:
        return None
    first = [(period, period.results[0]) for period in hits if period.results]
    rest = [(period, hit) for period in hits for hit in period.results[1:]]
    shown = await choice.matches(
        [*first, *rest], lambda found: hit_records(found[0].records)(found[1]), best=len(first),
    )
    kept = {id(hit) for _, hit in shown}
    for period in hits:
        period.results = [hit for hit in period.results if id(hit) in kept]
        vrids = {hit_vrid(hit) for hit in period.results}
        period.records = {vrid: record for vrid, record in period.records.items() if vrid in vrids}
    return choice


async def _build_contexts(
    state: ChatState, hits: list[_PeriodHits], choice: HitChoice | None = None, withheld: frozenset[str] = frozenset(),
) -> list[Any]:
    """Each period's hits as the units the model can be shown (None: no hits); no header names a record in
    ``withheld`` (what a review of the call left out)."""
    from app.modules.retrieval.context.builder import KnowledgeContextBuilder
    from app.modules.retrieval.selection_scope import connection_sources_of
    from app.modules.transformers.blob_storage import BlobStorage

    config_service = state.get("config_service")
    graph_provider = state.get("graph_provider")
    org_id = state.get("org_id", "")
    builder = KnowledgeContextBuilder(
        blob_store=BlobStorage(
            logger=state.get("logger", logger), config_service=config_service, graph_provider=graph_provider,
        ),
        graph_provider=graph_provider,
        org_id=org_id,
        user_id=knowledge_user_id_of(state),
        config_service=config_service,
        connection_sources=connection_sources_of(state.get("filters")),
        admit_ids=lambda ids: ids_by_turn_filters(state, graph_provider, org_id, ids),
        choice=choice,
    )
    is_multimodal_llm = bool(state.get("is_multimodal_llm", False))
    return await asyncio.gather(*(
        builder.build(h.results, h.records, is_multimodal_llm=is_multimodal_llm,
                      max_units=min(MAX_UNITS_PER_PERIOD + h.weight, SPAN_SEARCH_LIMIT), withheld=withheld)
        if h.results else _nothing()
        for h in hits
    ))


def _render_period(
    renderer: Any,  # noqa: ANN401
    context: Any,  # noqa: ANN401
    period_hits: _PeriodHits,
    date_field: str,
    share: int,
    shown: _Shown,
    shortener: Any,  # noqa: ANN401
) -> int:
    """Render one period's best units within ``share`` characters, its records
    oldest first, into ``shown``. Returns the characters used."""
    from app.modules.retrieval.context.renderer import Selection

    ranked = context.ranked
    selection = renderer.select(ranked, share)
    too_long: list[str] = []
    if (selection.chars or 0) > share:
        # The renderer always keeps a result's best unit, however long. One long
        # unit (a pull request diff) would take every later period's share, so it
        # is named for the fetch tool instead of shown.
        oversized = {id(unit) for unit in ranked if (renderer.select([unit], share).chars or 0) > share}
        too_long = list(dict.fromkeys(
            unit.get("virtual_record_id") or "" for unit in ranked if id(unit) in oversized
        ))
        selection = renderer.select([unit for unit in ranked if id(unit) not in oversized], share)

    by_record: dict[str, list[dict[str, Any]]] = {}
    for unit in selection.ranked:
        by_record.setdefault(unit.get("virtual_record_id") or "", []).append(unit)
    used = 0
    for vrid in sorted(by_record, key=lambda v: record_date_ms(period_hits.records.get(v), date_field) or 0):
        rendered = renderer.render(Selection(ranked=by_record[vrid]))
        shown.sections.append(rendered.text + "\n")
        used += len(rendered.text) + 1
        shown.units.extend(rendered.ranked)
        shown.images.extend(rendered.images)
        record = context.virtual_record_id_to_result.get(vrid)
        if record is not None:
            shown.records[vrid] = record
    if too_long:
        note = _too_long_note(too_long, context.virtual_record_id_to_result, shown.named)
        if shortener is not None:
            note = shortener.shorten_record_ids_in_text(note)
        shown.sections.append(note)
        used += len(note)
    return used


def _remember_shown(state: ChatState, shown: _Shown) -> None:
    """Record what was shown the way knowledgegraph__search does: the citation
    pipeline, the fetch tool and the retrieval trace all read these."""
    from app.utils.chat_helpers import merge_into_records_map, note_search_neighbours

    state["final_results"] = dedupe_append_final_results(state.get("final_results", []), shown.units)
    live = state.get("virtual_record_id_to_result")
    if not isinstance(live, dict):
        live = state["virtual_record_id_to_result"] = {}
    merge_into_records_map(live, shown.records)
    state["tool_records"] = dedupe_append_tool_records(state.get("tool_records"), list(shown.records.values()))
    note_retrieved_by(state, "vector", [
        (vrid, record.get("id") or record.get("_key"), record.get("record_name") or record.get("recordName"))
        for vrid, record in shown.records.items() if isinstance(record, dict)
    ])
    remember_shown_results(state, shown.units, shown.records)
    note_search_neighbours(state, shown.units, shown.records)
    remember_trail_groups(state, shown.units, shown.records)
    if shown.named:
        remember_record_ids(state, shown.named, names=shown.named)


async def _nothing() -> None:
    return None


_HEADER_RE = re.compile(r'^Timeline for ".*": (\d+) periods? from', re.MULTILINE)


def timeline_result_summary(args: dict[str, Any], result: ToolResult) -> str | None:
    """One-line activity summary of a timeline, plus the record names it showed."""
    text = result_text(result.content)
    match = _HEADER_RE.search(text) if text else None
    if not match:
        return search_result_summary(args, result)
    periods = int(match.group(1))
    names = [name.strip() for name in _RECORD_NAME_RE.findall(text) if name.strip()]
    header = (
        f"Searched {periods} period{'s' if periods != 1 else ''}, "
        f"found {len(names)} record{'s' if len(names) != 1 else ''}"
    )
    return header + "\n" + bullet_list(names) if names else header


__all__ = [
    "AUTO_TIMELINE_MIN_DAYS",
    "MAX_PERIODS",
    "TIMELINE_SUMMARIES_ENV_VAR",
    "TIMELINE_TOOL_NAME",
    "Period",
    "auto_timeline_field",
    "automatic_timeline_search",
    "execute_timeline_search",
    "plan_periods",
    "record_date_ms",
    "span_of",
    "timeline_result_summary",
    "timeline_search_response",
    "timeline_summaries_enabled",
    "without_timeline_unless_enabled",
]
