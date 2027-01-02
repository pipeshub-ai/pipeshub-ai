"""``RecordsSource``: what whoever makes one is told of the records behind a number."""

from __future__ import annotations

import pytest

from app.modules.dashboards.plan import plan_runs
from app.modules.dashboards.source import (
    RecordsRead,
    RecordsSource,
    _Noting,
    _Rows,
)
from app.modules.dashboards.words import request_anchor
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w


@pytest.mark.parametrize("folded", [False, True])
async def test_a_source_names_the_records_it_counted_unless_it_was_told_that_nobody_asks(
    monkeypatch: pytest.MonkeyPatch, folded: bool,
) -> None:
    """A tool notes every record behind its answer. It leaves ``folded`` out, and then the ids are there; where they are not, None says
    so, and not an empty set that reads as no record."""
    records = tickets("t", 3)
    definition = served.definition([{"type": "number", "title": "a", "width": "half", "query": "q"}], {"q": (TICKETS,)})
    with served.serving(monkeypatch):
        viewer = await served.viewer(served.Store(records), t.Request(w.ADMIN))
        source = RecordsSource(definition, request_anchor(viewer.now_ms, "UTC"), **({"folded": True} if folded else {}))
        outcome = await source.run(viewer, plan_runs(definition, ["t1"])[0], clock.monotonic() + 5)
    assert outcome.result is not None
    assert outcome.result.total == 3
    assert outcome.result.matched_ids == (None if folded else {r.id for r in records})


async def test_a_report_is_not_made_from_numbers_whose_records_nobody_noted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Who may open a report is decided by the records it was made from: "not known which" must never read as "none"."""
    records = tickets("t", 3)
    definition = served.definition([{"type": "number", "title": "a", "width": "half", "query": "q"}], {"q": (TICKETS,)})
    with served.serving(monkeypatch):
        viewer = await served.viewer(served.Store(records), t.Request(w.ADMIN))
        anchor, run = request_anchor(viewer.now_ms, "UTC"), plan_runs(definition, ["t1"])[0]
        read = RecordsRead()
        await read.source(definition, anchor).run(viewer, run, clock.monotonic() + 5)
        assert read.ids == {r.id for r in records}
        with pytest.raises(RuntimeError, match="must be known"):
            await _Noting(RecordsSource(definition, anchor, folded=True), RecordsRead()).run(viewer, run, clock.monotonic() + 5)


def test_a_new_read_of_records_does_not_pass_the_bounds_of_their_numbers_by() -> None:
    store = _Rows(served.Store([]))  # type: ignore[arg-type]
    assert store.get_record_query_candidates
    assert store.check_access
    with pytest.raises(AttributeError, match="bounds"):
        _ = store.sum_record_query_rows
