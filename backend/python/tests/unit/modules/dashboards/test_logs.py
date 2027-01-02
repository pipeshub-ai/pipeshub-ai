"""No line that answering a dashboard writes holds a word of the dashboard, of a record or of a person: not on success,
not when a part is refused, not when a store fails with such a word in its error."""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import time
from dataclasses import replace
from typing import Any

import pytest

from app.api.middlewares.request_log import RequestLogMiddleware
from app.modules.dashboards.limits import KEYED_SECONDS
from app.modules.demo_data import access as demo
from app.modules.retrieval.record_query import engine
from app.utils import clock
from app.utils.db_query_log import query_ended
from app.utils.logger import log_record_fields
from tests.support.log_capture import assert_text_free
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.at_random import Traced
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

CANARY = "zz-canary-41"
RECORDS = tickets("t", 3, labels=[CANARY], people=[{**w.person_on(w.ASSIGNEE, w.ADMIN), "name": f"{CANARY} person"}])
for record in RECORDS:
    record.name = f"{CANARY} title"


class Broken(served.Store):
    async def get_record_query_candidates(self, *_: Any, **__: Any) -> Any:  # noqa: ANN401
        raise RuntimeError(f"no such value: {CANARY}")

    async def get_nodes_by_field_in(self, *_: Any, **__: Any) -> Any:  # noqa: ANN401
        raise RuntimeError(f"no such node: {CANARY}")


@pytest.mark.parametrize("store", [served.Store, Broken])
async def test_no_line_holds_a_word_of_a_dashboard_or_a_record(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, store: type[served.Store],
) -> None:
    tiles = [
        {"type": "table", "title": f"{CANARY} tile", "width": "full", "query": "canary_q", "columns": ["title", "labels"],
         "sort": "newest", "rows": 2},
        {"type": "bar", "title": "b", "width": "half", "query": "canary_q", "group_by": {"field": "labels"}},
        {"type": "text", "title": "c", "width": "half", "text": f"{CANARY} text"},
        {"type": "number", "title": "d", "width": "half", "query": "keyed"},
    ]
    definition = served.definition(tiles, {
        "canary_q": (TICKETS, {"field": "labels", "in": [CANARY]}),
        "keyed": ({"field": "container", "in": [f"c-{CANARY}"]},
                  {"person": {"role": "assignee", "ids": [f"u-{CANARY}"]}})}, title=f"{CANARY} dashboard").data
    refused = copy.deepcopy(definition)
    refused["queries"]["canary_q"]["where"][1]["in"] = [CANARY, CANARY]
    said = {"definition": definition, "timezone": "UTC"}
    caplog.set_level(logging.DEBUG)
    with web(monkeypatch):
        service = Service(store(RECORDS))
        seen = [
            await service.post("evaluate", {**said, "tiles": ["t1", "t2", "t3"]}),
            await service.post("evaluate", {**said, "tiles": ["t4"]}),
            await service.post("evaluate", {**said, "tiles": ["t1"], "pageMarks": [{"tile": "t1", "mark": CANARY}]}),
            await service.post("evaluate", {**said, "definition": refused, "tiles": ["t1"], "draft": True}),
            await service.post("describe", said),
        ]
    assert [r.status_code for r in seen] == [200, 200, 400, 400, 200 if store is served.Store else 503]
    # The lines were caught, and the words were there to be written.
    assert any(r.getMessage() == "dashboards.evaluated" for r in caplog.records)
    assert store is Broken or CANARY in seen[0].text
    assert_text_free(caplog.records, CANARY, "canary_q")


async def test_no_line_holds_the_words_of_a_read_that_failed(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Each read of the store, and then the store of the limits, fails with the word in its error."""
    tiles = [{"type": "table", "title": "a", "width": "full", "query": q, "columns": ["title"], "sort": "newest", "rows": 2}
             for q in ("plain", "keyed")]
    keyed = ({"field": "container", "in": ["c-team"]}, {"person": {"role": "assignee", "ids": [w.ADMIN]}})
    definition = served.definition(tiles, {"plain": (TICKETS,), "keyed": keyed}).data
    caplog.set_level(logging.DEBUG)
    failed = 0
    with web(monkeypatch) as leases:
        for path, said in (("evaluate", {"tiles": ["t1"]}), ("evaluate", {"tiles": ["t2"]}), ("describe", {})):
            async def ask(store: Traced, path: str = path, said: dict[str, Any] = said) -> int:
                leases.held.clear()
                demo.clear_caches()
                return (await Service(store).post(path, {"definition": definition, "timezone": "UTC", **said})).status_code

            whole = Traced(tickets("t", 3))
            assert await ask(whole) == 200
            for at in range(len(whole.calls)):
                assert await ask(Traced(tickets("t", 3), at=at, says=f"no such value: {CANARY}")) in (200, 503)
                failed += 1

        async def down(*_: Any) -> bool:  # noqa: ANN401
            raise ConnectionError(f"no lease for {CANARY}")

        monkeypatch.setattr(leases, "try_acquire", down)
        assert await ask(Traced(tickets("t", 3))) == 503
    assert failed > 20
    assert_text_free(caplog.records, CANARY)


# --- how long a query with a key took, and what it read ----------------------------------------------------------------------

THEIRS = tickets("theirs", 40, container="c-break", direct=frozenset(), inherits=True, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])
_COUNTS_OR_TIMES = re.compile(r"\b(ms|scanned|admitted|duration\w*|elapsed|took|seconds)\b", re.IGNORECASE)


class _Lines(logging.Handler):
    """Every line the service writes, with the second it was written at."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.began, self.seen = clock.monotonic(), []

    def emit(self, record: logging.LogRecord) -> None:
        fields = {k: v for k, v in log_record_fields(record).items() if k not in ("request_id", "client_ip")}
        message = re.sub(r"\b[0-9a-f]{12}\b", "ID", record.getMessage())
        self.seen.append((round(clock.monotonic() - self.began, 3), record.name, record.levelname, message, fields))


class _Real(served.Store):
    """Its scans end after ``seconds``, and each is reported as slow, as the clients of the real stores do."""

    seconds = 0.0

    async def get_record_query_candidates(self, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
        await asyncio.sleep(self.seconds)
        if self.seconds:
            query_ended(logging.getLogger("app.store"), "a store", "query", time.perf_counter() - self.seconds,
                        describe=lambda _: (None, "internal", {}, True), skip=())
        return await super().get_record_query_candidates(*args, **kw)


async def _lines(
    monkeypatch: pytest.MonkeyPatch, path: str, where: Any, *, seconds: float = 0.0, fail: str | None = None,  # noqa: ANN401
    records: list[w.Record] = THEIRS, who: str = w.NO_ACCESS, value: int | None = None,
) -> list[Any]:
    number = {"type": "number", "title": "a", "width": "half", "query": "q"}
    body = {"definition": served.definition([number], {"q": where}).data, "timezone": "UTC", **({"tiles": ["t1"]} if path == "evaluate" else {})}
    root = logging.getLogger()
    monkeypatch.setattr(root, "level", logging.INFO)
    demo.clear_caches()
    with web(monkeypatch):
        store = _Real(records, fail=fail)
        store.seconds = seconds
        service = Service(store)
        service.app.add_middleware(RequestLogMiddleware)
        lines = _Lines()
        root.addHandler(lines)
        try:
            said = await service.post(path, body, who=who)
            assert said.status_code == 200
            assert value is None or said.json()["tiles"][0]["value"] == value
        finally:
            root.removeHandler(lines)
    return lines.seen


_COLLEAGUE = {"person": {"role": "assignee", "ids": [w.COLLEAGUE]}}
_NOBODY = {"person": {"role": "assignee", "ids": ["nobody-1"]}}


@pytest.mark.parametrize("fail", [None, "scan"])
@pytest.mark.parametrize(("path", "key", "other"), [
    ("evaluate", _COLLEAGUE, _NOBODY), ("describe", _COLLEAGUE, _NOBODY),
    ("evaluate", {"field": "container", "in": ["c-break"]}, {"field": "container", "in": ["c-nothing"]}),
])
async def test_no_line_of_a_query_with_a_key_tells_what_it_took(
    monkeypatch: pytest.MonkeyPatch, path: str, key: dict[str, Any], other: dict[str, Any], fail: str | None,
) -> None:
    """Forty records are behind the first, read in 1.2 seconds, and none behind the second: line for line the service writes
    the same, at the same seconds. Neither a field nor a line's own time says how long it took or what was read."""
    first = await _lines(monkeypatch, path, (key,), seconds=1.2, fail=fail)
    second = await _lines(monkeypatch, path, (other,), fail=fail)
    assert first == second
    assert {at for at, *_ in first} <= {0.0, KEYED_SECONDS}
    names = [message for *_, message, _ in first]
    assert names[-1] == "http.request.end"
    assert ("dashboards.evaluated" in names) == (path == "evaluate")
    assert not [line for line in first if _COUNTS_OR_TIMES.search(line[3]) or any(map(_COUNTS_OR_TIMES.search, line[4]))]
    # An outage is seen all the same.
    assert ("dashboards.run_failed" in names) == (fail is not None and path == "evaluate" and "person" in key)


async def test_the_lines_of_a_query_without_a_key_say_what_it_took(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = await _lines(monkeypatch, "evaluate", (TICKETS,), seconds=1.2)
    said = {message.split(" ID ")[0]: (at, fields) for at, name, _, message, fields in lines if "policy" not in name}
    assert set(said) == {"record query", "db.query.slow", "dashboards.evaluated", "http.request.end"}
    assert {at for at, _ in said.values()} == {1.2}
    assert said["dashboards.evaluated"][1]["duration_ms"] == pytest.approx(1200, abs=1)
    assert "duration_ms" in said["http.request.end"][1]


_NO_SUCH_LABEL = {"field": "labels", "in": ["nothing"]}


@pytest.mark.parametrize(("where", "value", "at", "answered"), [
    ((TICKETS,), 3, 0.6, 1.2), ((TICKETS, _COLLEAGUE), 3, 1.2, 1.2), ((TICKETS, _COLLEAGUE, _NO_SUCH_LABEL), None, KEYED_SECONDS, KEYED_SECONDS)])
async def test_a_tile_counted_record_by_record_after_all_has_its_number_and_one_line(
    monkeypatch: pytest.MonkeyPatch, where: Any, value: int | None, at: float, answered: float,  # noqa: ANN401
) -> None:
    """As when the judging of a record reads a value that the count does not ask the store for yet. The line of a query with a key
    is written with those of its answer: it tells of no other moment."""
    asks = engine.row_fields

    def without(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
        fields = asks(*args, **kw)
        return replace(fields, record=tuple(p for p in fields.record if p[0] != "contentState"))

    monkeypatch.setattr(engine, "row_fields", without)
    mine = tickets("t", 3, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])
    lines = await _lines(monkeypatch, "evaluate", where, seconds=0.6, records=mine, who=w.ADMIN, value=value)
    said = [(when, level, fields["field"]) for when, _, level, message, fields in lines if message == "record_query.counted_one_by_one"]
    assert said == [(at, "WARNING", "contentState")]
    assert [when for when, _, _, message, _ in lines if message == "dashboards.evaluated"] == [answered]
