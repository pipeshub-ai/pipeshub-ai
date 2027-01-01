"""Where a tile's numbers come from. ``RecordsSource`` asks the record query, the only source there is."""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Protocol

from app.modules.dashboards.contract import query_keys
from app.modules.dashboards.generated.enums import (
    CALENDAR_DATE_FIELDS,
    DATE_FIELDS,
    FIXED_FIELDS,
    FREE_FIELDS,
    NUMBER_FIELDS,
)
from app.modules.dashboards.limits import ENGINE_MARGIN_SECONDS
from app.modules.dashboards.plan import QueryRun, named_apps, to_record_query
from app.modules.dashboards.result import HoldsRole, RunOutcome
from app.modules.retrieval.entity_permissions import admit
from app.modules.retrieval.record_fields import FIELDS, Store
from app.modules.retrieval.record_query.engine import (
    SELF_ID,
    QueryNotRunnable,
    run_record_query,
)
from app.modules.retrieval.record_query.evaluate import ROW_SECTIONS, field_value
from app.modules.retrieval.record_query.extensions import ConditionNotRunnable
from app.modules.retrieval.record_query.folded import log_not_asked
from app.modules.retrieval.record_query.model import (
    PersonCondition,
    RecordQuery,
    RecordQueryResult,
    walk_conditions,
)
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.utils import clock
from app.utils.error_class import log_failure
from app.utils.time_conversion import utc_day

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.modules.dashboards.contract import Definition
    from app.modules.dashboards.viewer import Viewer
    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.retrieval.record_query.evaluate import Row
    from app.modules.retrieval.record_query.relative_time import TimeAnchor
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

# Beyond the first a number no longer tells one from the next, and nothing here counts so high; beyond the second, in
# milliseconds, a calendar has no day. NaN is inside neither.
_NUMBERS: Final = (-(2**53), 2**53)
_DATES: Final = (-62_135_596_800_000, 253_402_300_799_999)
# Where a row holds each such value: its section (None: the row itself), its name there, and what it may be. ``resolved`` of a
# pull request is read from its own section, by the names there.
_BOUNDS: Final = (*(("pullRequest", name, _DATES) for name in ("closedAt", "mergedAt")), *(
    (ROW_SECTIONS.get(FIELDS[name].store), str(FIELDS[name].row_name), bounds)
    for names, bounds in ((NUMBER_FIELDS, _NUMBERS), (DATE_FIELDS, _DATES)) for name in names
    if FIELDS[name].store is not Store.DERIVED))
_COLUMNS = (*FIXED_FIELDS, *FREE_FIELDS, *DATE_FIELDS, *NUMBER_FIELDS)


class TileSource(Protocol):
    async def run(self, viewer: Viewer, run: QueryRun, deadline: float) -> RunOutcome:
        """``run`` for ``viewer``, asked to end by ``deadline`` (``clock.monotonic``). It never raises for a store that
        does not answer: that is an outcome, with its error. The rows of its result are as ``row_shown`` gives them."""
        ...

    async def holds_role(self, viewer: Viewer, deadline: float) -> HoldsRole:
        """Whether the viewer holds any role on a record they can open."""
        ...


class _Rows:
    """The store, without the numbers and dates in its rows that no source should have sent: a record then holds none,
    instead of taking the sum, or the page, of all the others with it."""

    def __init__(self, graph: IGraphDBProvider) -> None:
        self._graph = graph

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - whatever the store has under that name
        if "record_query" in name and name != "get_record_query_candidates":
            raise AttributeError(f"{name} reads values of records: give it the bounds of this class first")
        return getattr(self._graph, name)

    async def get_record_query_rows(self, *args: Any, **kw: Any) -> list[Row]:  # noqa: ANN401
        rows = await self._graph.get_record_query_rows(*args, **kw)
        for row in rows:
            _leave_out_odd(row)
        return rows

    async def count_record_query_rows(self, *args: Any, **kw: Any) -> list[tuple[Row, int]]:  # noqa: ANN401
        found = await self._graph.count_record_query_rows(*args, **kw)
        for row, _ in found:
            _leave_out_odd(row)
        return found


def _leave_out_odd(row: Row) -> None:
    for section, name, (least, most) in _BOUNDS:
        held = row if section is None else row.get(section)
        if held and isinstance(value := held.get(name), int | float) and not least <= value <= most:
            row.update({name: None} if section is None else {section: {**held, name: None}})


class RecordsSource:
    """The tiles of one definition, every date of theirs read at one ``anchor``. ``folded``: whoever asks shows the numbers
    and never needs to know which records they were counted from; a result then says so (``matched_ids`` is None)."""

    def __init__(self, definition: Definition, anchor: TimeAnchor, *, folded: bool = False) -> None:
        self._definition, self._anchor, self._folded = definition, anchor, folded

    async def run(self, viewer: Viewer, run: QueryRun, deadline: float) -> RunOutcome:
        try:
            asked = self._definition.data["queries"][run.query]
            apps, _ = named_apps(asked, _access(viewer).app_ids)
            query = to_record_query(self._definition, run, self._anchor, in_apps=bool(apps))
            for condition in walk_conditions(query.where):
                if isinstance(condition, PersonCondition) and condition.person.name == SELF_ID:
                    condition.person.ids = [SELF_ID]
            # How much a query with a key read, and in what time, is told nowhere.
            result = await self._ask(viewer, query, deadline, told=not query_keys(asked), apps=apps or None)
            if result.rows:
                result.rows = await _rows_shown(viewer, [str(r["record_id"]) for r in result.rows], deadline)
        except (QueryNotRunnable, ConditionNotRunnable):
            return RunOutcome("too_broad")
        except Exception as exc:
            # Not logged here: the moment a line is written tells how long the run took. Whoever answers logs it at the end.
            return RunOutcome("failed", error=exc)
        # The record query reads no list of what a person may open yet, so none was cut (``reach_cut``).
        return RunOutcome("finished", result)

    async def holds_role(self, viewer: Viewer, deadline: float) -> HoldsRole:
        anyone = RecordQuery.model_validate({"where": [{"person": {"ids": [SELF_ID]}}], "limit": 0})
        try:
            held = await self._ask(viewer, anyone, deadline, told=False)
        except Exception as exc:
            log_failure(logger, "dashboards.role_question_failed", exc, include_error_text=False)
            return "unknown"
        if held.not_asked is not None:
            log_not_asked(logger, held.not_asked)
        if held.total or held.archived_not_counted:
            return "yes"
        return "no" if held.checked_all and not held.unjudged else "unknown"

    async def _ask(self, viewer: Viewer, query: RecordQuery, deadline: float, *, told: bool, apps: frozenset[str] | None = None) -> RecordQueryResult:
        return await run_record_query(
            _Rows(viewer.graph), _access(viewer), query,  # type: ignore[arg-type]
            user_id=viewer.user_id, anchor=self._anchor,
            people_and_companies=viewer.policy is not None and viewer.policy.people_and_companies,
            deadline_seconds=max(0.0, deadline - ENGINE_MARGIN_SECONDS - clock.monotonic()), closing_line=told, apps=apps,
            pointers=False,  # none of its notes is said
            folded=self._folded)


def _access(viewer: Viewer) -> EntityAccessContext:
    if viewer.context is None:
        raise ValueError("nothing is counted for a viewer whose access could not be read")
    return viewer.context


async def _rows_shown(viewer: Viewer, ids: list[str], deadline: float) -> list[dict[str, Any]]:
    """The records ``ids`` in their order, read again under a check of their own: the record query's rows have a due
    date only where the question reads it. One the viewer can no longer open is left out."""
    context = _access(viewer)
    proof = await admit(viewer.graph, context, ids)
    rows = await _Rows(viewer.graph).get_record_query_rows(
        context.org_id, admitted=proof, pushdown=Pushdown(), timeout_seconds=max(0.0, deadline - clock.monotonic()),
    ) if proof.ids else []
    by_id = {str(r["_key"]): r for r in rows}
    return [row_shown(by_id[i], context.app_names) for i in ids if i in by_id]


def row_shown(row: Row, app_names: Mapping[str, str]) -> dict[str, Any]:
    """A record as a table shows it: every column a table may have that the record fills in, and its address inside the
    product. A link its source gave is not among them, since a source may hide it."""
    cells = {name: _cell(name, field_value(row, name)) for name in _COLUMNS}
    return {
        "record_id": str(row["_key"]), "title": row.get("recordName") or "", "url": f"/record/{row['_key']}",
        "app": app_names.get(str(row.get("connectorId") or "")),
        "cells": {name: value for name, value in cells.items() if value not in (None, "", [])},
    }


def _cell(name: str, value: Any) -> Any:  # noqa: ANN401 - a field is text, a number, a time or a list
    if value is None or name not in DATE_FIELDS:
        return value
    if name in CALENDAR_DATE_FIELDS:
        return utc_day(value)
    return dt.datetime.fromtimestamp(value / 1000, tz=dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass
class RecordsRead:
    """Which records the numbers of an answer come from: they are here once the evaluator was given ``source`` to ask."""

    ids: set[str] = field(default_factory=set[str])
    # One of the records that each query counted, the same one each time.
    one_of: dict[str, str] = field(default_factory=dict[str, str])

    def source(self, definition: Definition, anchor: TimeAnchor) -> TileSource:
        return _Noting(RecordsSource(definition, anchor), self)


@dataclass(frozen=True)
class _Noting:
    inner: RecordsSource
    read: RecordsRead

    async def run(self, viewer: Viewer, run: QueryRun, deadline: float) -> RunOutcome:
        outcome = await self.inner.run(viewer, run, deadline)
        if outcome.result is not None:
            counted = outcome.result.matched_ids
            if counted is None:  # counted by combinations: who may open the report would be decided without these records
                raise RuntimeError("which records a report's number was counted from must be known")
            if counted:
                self.read.ids |= counted
                self.read.one_of[run.query] = min(counted)
        return outcome

    async def holds_role(self, viewer: Viewer, deadline: float) -> HoldsRole:
        return await self.inner.holds_role(viewer, deadline)


__all__ = ["RecordsRead", "RecordsSource", "TileSource", "row_shown"]
