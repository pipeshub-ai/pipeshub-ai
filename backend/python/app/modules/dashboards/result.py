"""What a tile may claim about the records behind it.

``tile_result`` is pure and total: how a run ended, what it found and what is known of the person looking go in, one
status, one reason and a value or none come out. The rules are read from the top and the first that fits decides
(``AGENTS.md`` in this folder has them as a table). A number is shown only when nothing that would change it is hidden
from the person: a zero nobody finished counting, an average of a part and a line with months missing are not shown.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, get_args

from app.connectors.core.base.data_processor.record_people import PARTIAL_ROLE_NOTES
from app.modules.dashboards.words import GROUPS
from app.modules.retrieval.record_query import policy

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.modules.retrieval.record_query.model import RecordQueryResult

Status = Literal["ok", "partial", "failed", "unsupported"]
Ended = Literal["finished", "timed_out", "failed", "too_broad"]
# Why this answer cannot count a tile at all, for anyone in the same position; never says what a record holds.
Unsupported = Literal["switched_off", "people_not_allowed", "store_cannot_answer", "limited_to_folders",
                      "collection_and_folder", "newer_version", "needs_repair"]
Reason = Literal[
    "at_least", "source_unsettled",  # always with a value
    "nothing_visible", "unfinished", "undecided", "no_account_matched",  # never with one
    "too_slow", "unavailable", "too_broad",
]
Keys = Literal["none", "others_all_visible", "others"]
HoldsRole = Literal["yes", "no", "unknown", "not_asked"]

# A line shows at most this many months in a row.
LINE_MONTHS: Final = GROUPS
_NO_RESULT: Final[Mapping[Ended, Reason]] = MappingProxyType(
    {"timed_out": "too_slow", "failed": "unavailable", "too_broad": "too_broad"})
_NOTHING: Final[Mapping[str, int]] = MappingProxyType({})
# What the record query says when a source does not tell everybody who holds a role, or does not yet: a record may be missing from the count, and
# none is in it that should not be. Any other of its lines is about a source that is read again, whose number can go either way.
_MAY_BE_MORE: Final = frozenset({
    policy.COMMENTERS_NOT_ALL_READ, policy.CHAT_AUTHORS_NOT_ALL_READ, policy.ROLES_STILL_CHECKED, *PARTIAL_ROLE_NOTES.values()})


@dataclass(frozen=True)
class RunOutcome:
    """How one run of the record query ended, with its result when it gave one. ``reach_cut``: the list of what the
    person may open was itself not read to its end, so nothing found says nothing about what is there. ``error``: what a
    failed run failed with, for whoever answers to log."""

    ended: Ended
    result: RecordQueryResult | None = None
    reach_cut: bool = False
    error: Exception | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.ended not in get_args(Ended) or (self.ended == "finished") != (self.result is not None):
            raise ValueError("a run has a result exactly when it finished")


@dataclass(frozen=True)
class ViewerFacts:
    """What the result depends on beside the run. ``keys`` is ``others`` when the query names another person, or no
    container or parent it names is one the viewer is shown; ``needs_me`` when every match must be the
    viewer's own; ``caller_holds_role`` whether they hold any role on a record they can open; ``left_out`` when the list of
    what they can open is known to miss something."""

    keys: Keys = "none"
    needs_me: bool = False
    caller_holds_role: HoldsRole = "not_asked"
    unsupported: Unsupported | None = None
    access_unread: bool = False
    left_out: bool = False


@dataclass(frozen=True)
class TileGroup:
    key: str
    label: str
    count: int


@dataclass(frozen=True)
class TileResult:
    """What a tile shows. Every count is of records the viewer can open.

    ``value`` is None when there is no number to show; ``total`` is then the count beside "no values", or None when the
    count itself is not claimed. ``lower_bound`` is what was found so far beside a value that is not shown, never the
    tile's value. ``other_groups`` is None when it is not known. ``older`` counts the records in months before a line's
    first. ``next_mark`` is the record query's own; whoever sends it on seals it."""

    status: Status
    reason: Reason | Unsupported | None = None
    value: float | None = None
    total: int | None = None
    lower_bound: int | None = None
    groups: tuple[TileGroup, ...] = ()
    other_groups: int | None = None
    groups_capped: bool = False
    ungrouped: int = 0
    older: int = 0
    rows: tuple[Mapping[str, Any], ...] = ()
    next_mark: str | None = None
    # Records that could not be judged, matches without the measured number, records without a field the query asks
    # about, and those of a kind it is not kept for, by field; archived matches, which are never counted.
    undecided: int = 0
    without_number: int = 0
    lacking: Mapping[str, int] = field(default_factory=lambda: _NOTHING)
    never_carried: Mapping[str, int] = field(default_factory=lambda: _NOTHING)
    archived: int = 0
    # What is missing is a source that was not read, which a narrower question does not change.
    left_out: bool = False


def tile_result(outcome: RunOutcome, tile: Mapping[str, Any], facts: ViewerFacts) -> TileResult:
    if facts.unsupported is not None:
        return TileResult("unsupported", facts.unsupported)
    if facts.access_unread:
        return TileResult("failed", "unavailable")
    result = outcome.result
    if facts.keys == "others" and (result is None or not result.total):
        # Whatever the run did, and nothing beside it: a key the viewer was not shown gets one answer. How far the list of
        # what they may open was read is about them, not about the key.
        left_out = facts.left_out or (result is not None and result.sources_left_out)
        return TileResult("partial", "unfinished" if outcome.reach_cut or left_out else "nothing_visible", left_out=left_out)
    if result is None:
        return TileResult("failed", _NO_RESULT[outcome.ended])
    said = TileResult(
        "ok", undecided=result.unjudged, lacking=dict(result.lacking), never_carried=dict(result.never_carried),
        archived=result.archived_not_counted, left_out=result.sources_left_out)
    unread = outcome.reach_cut or not result.checked_all
    counts = "measure" not in tile
    open_ones = bool(result.unjudged or result.unknown)
    # A record nobody will tell of, or a number that is not known, leaves the answer as open as a record that is not judged.
    unjudged = (open_ones or (bool(result.not_exact) and _MAY_BE_MORE.issuperset(result.not_exact))
                or (not counts and bool(result.value_unknown)))
    if not result.total:
        return _zero(result, tile, facts, said, unread=unread, unjudged=unjudged)
    if unread or unjudged:
        # A record that is counted now may be one that does not match: what was found is then no lower bound of anything.
        bound = policy.NO_LOWER_BOUND.isdisjoint(result.not_exact)
        if counts and tile["type"] != "line" and bound:
            return replace(_valued(result, tile, said, whole=not (unread or open_ones)), status="partial", reason="at_least")
        why: Reason = "unfinished" if unread or counts else "undecided"
        return replace(said, status="partial", reason=why, lower_bound=result.total if bound else None)
    if tile["type"] == "line" and result.groups_capped:
        # The months shown are the latest of those that were held: one that was not may be later than all of them.
        # What was found is a least number only while no source is read again: then it can also be too high.
        return replace(said, status="partial", reason="unfinished", lower_bound=None if result.not_exact else result.total)
    if result.not_exact:
        if not counts and result.value is None:  # a count shares its run with a sum, whose value this is
            return replace(said, status="partial", reason="undecided")
        return replace(_valued(result, tile, said), status="partial", reason="source_unsettled")
    return _valued(result, tile, said)


def _zero(
    result: RecordQueryResult, tile: Mapping[str, Any], facts: ViewerFacts, said: TileResult, *, unread: bool, unjudged: bool,
) -> TileResult:
    why: Reason | None = None
    if unread:
        why = "unfinished"
    elif unjudged or result.not_exact:
        why = "undecided"
    elif facts.needs_me and facts.caller_holds_role == "no":
        why = "no_account_matched"
    elif facts.needs_me and facts.caller_holds_role != "yes":
        why = "unfinished"
    if why is not None:
        return replace(said, status="partial", reason=why)
    # The record query gives no value for a sum over nothing, which is 0; an average, smallest or largest has none.
    adds_up = tile.get("measure", {}).get("op", "sum") == "sum"
    return replace(said, value=0.0 if adds_up else None, total=0, other_groups=0 if tile["type"] == "bar" else None)


def _valued(result: RecordQueryResult, tile: Mapping[str, Any], said: TileResult, *, whole: bool = True) -> TileResult:
    """The value, and the bars, months or rows of it. When not ``whole`` they are some of them, in no order that can be
    promised: so no number of groups left out, and no page after this one."""
    said = replace(said, total=result.total, value=result.value if "measure" in tile else float(result.total),
                   without_number=result.value_missing if "measure" in tile else 0)
    if tile["type"] == "table":
        return replace(said, rows=tuple(result.rows), next_mark=result.next_cursor if whole else None)
    if tile["type"] not in ("bar", "line"):
        return said
    groups = tuple(TileGroup(g.key, g.label, g.count) for g in result.groups)
    said = replace(said, ungrouped=sum(g.count for g in result.unassigned), groups_capped=result.groups_capped)
    if tile["type"] == "bar":
        known = whole and not result.other_groups_at_least
        return replace(said, groups=groups, other_groups=result.other_groups if known else None)
    months = _in_a_row(groups)
    return replace(said, groups=months, older=result.total - said.ungrouped - sum(g.count for g in months))


def _in_a_row(groups: tuple[TileGroup, ...]) -> tuple[TileGroup, ...]:
    """The months up to the latest that holds a record, at most ``LINE_MONTHS`` of them, the empty ones between as 0."""
    counted = {_month(g.key): g for g in groups}
    if not counted:
        return ()
    last = max(counted)
    keys = {at: f"{at // 12:04}-{at % 12 + 1:02}" for at in range(max(min(counted), last - LINE_MONTHS + 1), last + 1)}
    return tuple(counted.get(at) or TileGroup(key, key, 0) for at, key in keys.items())


def _month(key: str) -> int:
    year, month = key.split("-")
    return int(year) * 12 + int(month) - 1


__all__ = [
    "LINE_MONTHS",
    "Ended",
    "HoldsRole",
    "Keys",
    "Reason",
    "RunOutcome",
    "Status",
    "TileGroup",
    "TileResult",
    "Unsupported",
    "ViewerFacts",
    "tile_result",
]
