"""From tiles to the record query: which questions to ask, and each as the record query takes it.

One run of the record query answers a total, one sum, one grouping and one page of rows, all from the same records, so
the tiles on one query share a run wherever they can and their numbers agree. Nothing here reads a store or a clock.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from app.modules.dashboards.contract import (
    Definition,
    Json,
    QueryKey,
    TileNotRunnable,
    TileRef,
)
from app.modules.dashboards.generated.enums import DATE_FIELDS
from app.modules.dashboards.words import GROUPS, date_bound
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.paging import decode_cursor

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping

    from app.modules.retrieval.record_query.relative_time import TimeAnchor

_NO_MARKS: Mapping[TileRef, str] = MappingProxyType({})


class PageMarkRefused(ValueError):
    """A page mark for a tile that has no next page, or one made for another sort."""


@dataclass(frozen=True)
class Page:
    sort: str
    rows: int
    mark: str | None = None


@dataclass(frozen=True)
class QueryRun:
    """One question to the record query and the tiles its answer serves."""

    query: str
    tiles: tuple[TileRef, ...]
    measure: Mapping[str, str] | None = None
    group_by: Mapping[str, str] | None = None
    page: Page | None = None

    def joined(self, other: QueryRun) -> QueryRun | None:
        """One run that answers both, or None when they ask for different things of the same kind."""
        if self.query != other.query:
            return None
        merged = {}
        for part in ("measure", "group_by", "page"):
            mine, theirs = getattr(self, part), getattr(other, part)
            if mine is not None and theirs is not None and mine != theirs:
                return None
            merged[part] = theirs if mine is None else mine
        return replace(self, tiles=(*self.tiles, *other.tiles), **merged)


def plan_runs(
    definition: Definition, tiles: Iterable[TileRef], marks: Mapping[TileRef, str] = _NO_MARKS,
) -> tuple[QueryRun, ...]:
    """The fewest runs that answer ``tiles``. ``marks`` say where the next page of a table starts; they come with the
    request and are no part of a definition. Raises TileNotRunnable for a tile that has no answer."""
    asked = {ref: definition.tile(ref) for ref in tiles}
    for ref in marks:
        if ref not in asked or asked[ref]["type"] != "table":
            raise PageMarkRefused("a page mark is for a table that was asked for")
    runs: list[QueryRun] = []
    for ref, tile in asked.items():
        if tile["type"] == "text":
            continue
        one = QueryRun(tile["query"], (ref,), tile.get("measure"), tile.get("group_by"), _page(tile, marks.get(ref)))
        for place, run in enumerate(runs):
            if (both := run.joined(one)) is not None:
                runs[place] = both
                break
        else:
            runs.append(one)
    return tuple(runs)


def _page(tile: Mapping[str, Any], mark: str | None) -> Page | None:
    if tile["type"] != "table":
        return None
    if mark is not None:
        try:
            decode_cursor(tile["sort"], mark)
        except ValueError:
            raise PageMarkRefused("not a page mark of this table") from None
    return Page(tile["sort"], tile["rows"], mark)


def to_record_query(definition: Definition, run: QueryRun, anchor: TimeAnchor, *, in_apps: bool = False) -> RecordQuery:
    """``run`` as the record query takes it, every date read at ``anchor``. The person looking is still ``me``: who that
    is belongs to whoever runs it. ``in_apps``: its container condition names whole apps (``named_apps``), which the
    record query takes beside the question and not in it, so that condition is left out."""
    week = definition.data["weekStartsOn"]
    asked: dict[str, Any] = {
        "where": [_condition(c, anchor, week) for c in definition.data["queries"][run.query]["where"]
                  if not (in_apps and "container" in c)],
        "limit": 0,
    }
    if run.measure is not None:
        asked["aggregate"] = dict(run.measure)
    if run.group_by is not None:
        asked |= {"group_by": dict(run.group_by), "top": GROUPS}
    if run.page is not None:
        asked |= {"limit": run.page.rows, "sort": run.page.sort, "cursor": run.page.mark}
    query = RecordQuery.model_validate(asked)
    if run.group_by is not None and "month" in run.group_by:
        query.keep_latest_months()
    query.anchor_time(anchor)
    return query


def without_places(where: Iterable[Mapping[str, Any]], shown: Callable[[QueryKey], bool]) -> list[Json] | None:
    """``where`` without the containers and parents that are not ``shown``, as if they did not exist; None when nothing can
    match any more. A hidden one and one that names nothing so ask the same question."""
    left = _kept({"all_of": list(where)}, shown)
    if isinstance(left, bool):
        return [] if left else None
    return left["all_of"]


def named_apps(query: Mapping[str, Any], apps: Collection[str]) -> tuple[frozenset[str], bool]:
    """Those of ``apps`` that ``query`` names as a container, and whether it names another container beside them: one
    question asks for whole apps or for containers inside them, not for either."""
    ids = {i for c in query["where"] for i in c.get("container", {}).get("ids", ())}
    return frozenset(ids & {*apps}), bool(ids & {*apps}) and not ids <= {*apps}


def _kept(condition: Mapping[str, Any], shown: Callable[[QueryKey], bool]) -> Json | bool:
    """What is left of a condition, or whether it now holds for every record or for none."""
    for kind in ("container", "parent"):
        if ids := condition.get(kind, {}).get("ids"):
            seen = [i for i in ids if shown(QueryKey(kind, i))]
            return {kind: {"ids": seen}} if seen else False
    if "not" in condition:
        inner = _kept(condition["not"], shown)
        return not inner if isinstance(inner, bool) else {"not": inner}
    for group, decides in (("all_of", False), ("any_of", True)):
        if group in condition:
            parts = [_kept(c, shown) for c in condition[group]]
            if any(part is decides for part in parts):
                return decides
            kept = [part for part in parts if not isinstance(part, bool)]
            return {group: kept} if kept else not decides
    return dict(condition)


def _condition(condition: Mapping[str, Any], anchor: TimeAnchor, week: str) -> dict[str, Any]:
    ((head, value), *_) = sorted(condition.items(), key=lambda part: part[0] != "field")
    if head == "field":
        bounds = {side: date_bound(condition[side], anchor, week)
                  for side in ("from", "to") if side in condition and value in DATE_FIELDS}
        return {**condition, **bounds}
    if head == "person":
        return {"person": {"role": value["role"], "name": "me"} if "is" in value else value}
    if head in ("container", "parent"):
        return {"field": head, **({"in": value["ids"]} if "ids" in value else value)}
    if head == "not":
        return {"not": _condition(value, anchor, week)}
    return {head: [_condition(c, anchor, week) for c in value]}


__all__ = ["GROUPS", "Page", "PageMarkRefused", "QueryRun", "TileNotRunnable", "named_apps", "plan_runs", "to_record_query", "without_places"]
