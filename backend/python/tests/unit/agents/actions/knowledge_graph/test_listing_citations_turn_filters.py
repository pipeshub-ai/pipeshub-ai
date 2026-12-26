"""A listing never hands out a Citation ID for a record the turn's own filters leave out.

A file added to a knowledge base inside the chat's date range can carry its own date from outside it (its file
date). Search and ``fetch_record`` date a record by that source date, so ``fetch_record`` says the file is outside
the filters; the listing used to cite it anyway, and an answer could show it as a source. ``cite_listed_records``
holds each listed record to the turn's dates and people the way ``fetch_record`` does. The listing still shows the row.
"""

from __future__ import annotations

import asyncio
import random
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.actions.knowledge_graph.listing_citations import (
    LISTING_CITATIONS_OFF_KEY,
    cite_listed_records,
)
from app.agents.actions.knowledge_graph.ops.scope import (
    OUTSIDE_DATE_FILTER_MESSAGE,
    OUTSIDE_FILTERS_MESSAGE,
    OUTSIDE_FILTERS_MESSAGES,
    OUTSIDE_PEOPLE_FILTER_MESSAGE,
    outside_filters_message,
    turn_filter_name,
)
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY

DAY = 86_400_000
D10, D15, D30 = (1_760_000_000_000 + n * DAY for n in (10, 15, 30))
TURN = {"source_created_after_ms": D10, "source_created_before_ms": D10 + 10 * DAY}
FRONTEND = "https://pipeshub.example"
# Added inside the range (its createdAtTimestamp), dated outside it by its own source date: the bug's record.
ADDED_IN_RANGE_DATED_OUT = "r-out"
DATED_IN = "r-in"
OTHER_ORG = "r-other-org"
GUESSED = "r-guessed"


def _row(record_id: str, source_created: int) -> dict[str, Any]:
    return {
        "id": record_id, "isFile": True, "mimeType": "text/plain", "origin": "CONNECTOR",
        "sourceCreatedAtTimestamp": source_created, "sourceLastModifiedTimestamp": source_created,
    }


# What the date gate reads (every org's ids are readable by id; the gate only narrows).
ROWS = {
    DATED_IN: _row(DATED_IN, D15),
    ADDED_IN_RANGE_DATED_OUT: _row(ADDED_IN_RANGE_DATED_OUT, D30),
    OTHER_ORG: _row(OTHER_ORG, D15),
}
# What the org-scoped load returns: the caller's org holds only these two.
ORG_DOCS = {
    rid: {"_key": rid, "recordName": rid, "recordType": "FILE", "connectorName": "KB", "webUrl": f"https://kb/{rid}"}
    for rid in (DATED_IN, ADDED_IN_RANGE_DATED_OUT)
}


def _graph() -> AsyncMock:
    graph = AsyncMock()

    async def rows(_collection: str, _field: str, ids: list[str], **_: object) -> list[dict]:
        return [ROWS[i] for i in ids if i in ROWS]

    async def docs(ids: list[str], _org: str) -> list[dict]:
        return [ORG_DOCS[i] for i in ids if i in ORG_DOCS]

    async def kinds(_org: str, ids: list[str]) -> dict[str, str]:
        # The store names only the caller's org's live nodes (the date gate refuses any other id).
        return {i: "records" for i in ids if i in ORG_DOCS}

    graph.get_nodes_by_field_in = AsyncMock(side_effect=rows)
    graph.org_node_kinds = AsyncMock(side_effect=kinds)
    graph.get_records_by_record_ids = AsyncMock(side_effect=docs)
    return graph


def _state(*, dates: dict | None = None, **extra: object) -> dict:
    config = AsyncMock()
    config.get_config.return_value = {"frontend": {"publicEndpoint": FRONTEND}}
    return {"config_service": config, "filters": {}, **({TURN_TIME_RANGE_STATE_KEY: dates} if dates else {}), **extra}


def _cited(state: dict) -> set[str]:
    return {r["id"] for r in state.get("tool_records") or []}


FACTS = {DATED_IN: "Created", ADDED_IN_RANGE_DATED_OUT: "Created"}


class TestDatesHoldForCitations:
    async def test_a_record_added_in_range_but_dated_outside_it_gets_no_citation_id(self) -> None:
        state = _state(dates=TURN)
        refs = await cite_listed_records(state, _graph(), "org-1", FACTS)
        assert set(refs) == {DATED_IN}
        assert _cited(state) == {DATED_IN}

    async def test_without_dates_every_listed_record_is_cited(self) -> None:
        state = _state()
        graph = _graph()
        refs = await cite_listed_records(state, graph, "org-1", FACTS)
        assert set(refs) == set(FACTS)
        graph.get_nodes_by_field_in.assert_not_awaited()

    async def test_a_listing_of_only_records_outside_the_dates_cites_nothing_and_reads_no_record(self) -> None:
        state = _state(dates=TURN)
        graph = _graph()
        assert await cite_listed_records(state, graph, "org-1", {ADDED_IN_RANGE_DATED_OUT: "x"}) == {}
        assert not state.get("tool_records") and "citation_ref_mapper" not in state
        graph.get_records_by_record_ids.assert_not_awaited()

    async def test_a_date_check_that_fails_cites_nothing(self) -> None:
        state = _state(dates=TURN)
        graph = _graph()
        graph.get_nodes_by_field_in = AsyncMock(side_effect=RuntimeError("graph down"))
        assert await cite_listed_records(state, graph, "org-1", FACTS) == {}
        assert not state.get("tool_records")


class TestPeopleHoldForCitations:
    async def test_a_record_outside_the_turns_people_gets_no_citation_id(self) -> None:
        state = _state()
        with patch(
            "app.agents.actions.knowledge_graph.ops.turn_people.ids_by_turn_people",
            AsyncMock(return_value={DATED_IN}),
        ):
            refs = await cite_listed_records(state, _graph(), "org-1", FACTS)
        assert set(refs) == {DATED_IN}

    async def test_a_people_check_that_fails_cites_nothing(self) -> None:
        state = _state()
        with patch(
            "app.agents.actions.knowledge_graph.ops.turn_people.ids_by_turn_people",
            AsyncMock(side_effect=RuntimeError("scope down")),
        ):
            assert await cite_listed_records(state, _graph(), "org-1", FACTS) == {}


class TestOtherOrgsAndGuessedIds:
    async def test_another_orgs_id_and_a_guessed_id_get_no_citation_id_under_dates(self) -> None:
        state = _state(dates=TURN)
        graph = _graph()
        refs = await cite_listed_records(
            state, graph, "org-1", {DATED_IN: "x", OTHER_ORG: "y", GUESSED: "z"},
        )
        # The other org's record may pass a date gate that only reads dates; the load is scoped to the caller's org.
        assert set(refs) == {DATED_IN}
        assert _cited(state) == {DATED_IN}
        assert all(call.args[1] == "org-1" for call in graph.get_records_by_record_ids.await_args_list)

    async def test_another_orgs_id_and_a_guessed_id_get_no_citation_id_without_filters(self) -> None:
        state = _state()
        refs = await cite_listed_records(state, _graph(), "org-1", {OTHER_ORG: "y", GUESSED: "z"})
        assert refs == {} and not state.get("tool_records")

    async def test_an_empty_org_cites_nothing_the_graph_does_not_return(self) -> None:
        graph = _graph()
        graph.get_records_by_record_ids = AsyncMock(return_value=[])
        assert await cite_listed_records(_state(dates=TURN), graph, "", FACTS) == {}


class TestTheRefusalNamesTheFilter:
    def test_it_names_the_filter_the_turn_set(self) -> None:
        assert turn_filter_name(_state(dates=TURN)) == "date filter"
        assert outside_filters_message(_state(dates=TURN)) == OUTSIDE_DATE_FILTER_MESSAGE
        people = _state(filters={"people": [{"roles": ["author"], "ids": ["u-1"]}]})
        assert outside_filters_message(people) == OUTSIDE_PEOPLE_FILTER_MESSAGE
        both = {**people, TURN_TIME_RANGE_STATE_KEY: TURN}
        assert outside_filters_message(both) == OUTSIDE_FILTERS_MESSAGE
        assert {OUTSIDE_DATE_FILTER_MESSAGE, OUTSIDE_PEOPLE_FILTER_MESSAGE, OUTSIDE_FILTERS_MESSAGE} == set(
            OUTSIDE_FILTERS_MESSAGES,
        )

    def test_it_never_calls_the_filter_an_access_restriction(self) -> None:
        for message in OUTSIDE_FILTERS_MESSAGES:
            assert "access" not in message.lower() and "filter" in message
            assert "date" in message or "people" in message


# ---------------------------------------------------------------------------
# Regression cases from QA: both filters at once, undated records, a missing org, the API switch, a big page,
# concurrent listings, and generated worlds (fixed seeds, so every xdist worker collects the same tests; the seed is in the assertion message).
# A listed record with no source date is shown by the listing but not cited: it is outside a date filter for
# ``fetch_record`` too, so no answer cites what a read would refuse.
# ---------------------------------------------------------------------------
T0 = 1_760_000_000_000
WIN = {"source_created_after_ms": T0, "source_created_before_ms": T0 + 10 * DAY}
PROBE_PEOPLE = {"people": [{"roles": ["author"], "ids": ["u-1"]}]}


def _probe_graph(rows: dict[str, dict], org_docs: set[str]) -> AsyncMock:
    g = AsyncMock()

    async def by_field(_c: str, _f: str, ids: list[str], **_: object) -> list[dict]:
        return [rows[i] for i in ids if i in rows]

    async def docs(ids: list[str], _org: str) -> list[dict]:
        return [{"_key": i, "recordName": i, "recordType": "FILE", "connectorName": "KB", "webUrl": f"https://kb/{i}"}
                for i in ids if i in org_docs]

    async def kinds(_org: str, ids: list[str]) -> dict[str, str]:
        return {i: "records" for i in ids if i in org_docs}

    g.get_nodes_by_field_in = AsyncMock(side_effect=by_field)
    g.get_records_by_record_ids = AsyncMock(side_effect=docs)
    g.org_node_kinds = AsyncMock(side_effect=kinds)
    return g


def _probe_row(rid: str, src: int | None) -> dict[str, Any]:
    r: dict[str, Any] = {"id": rid, "isFile": True, "mimeType": "text/plain", "origin": "UPLOAD"}
    if src is not None:
        r["sourceCreatedAtTimestamp"] = src
        r["sourceLastModifiedTimestamp"] = src
    return r


def _probe_state(**extra: object) -> dict:
    config = AsyncMock()
    config.get_config.return_value = {"frontend": {"publicEndpoint": "https://pipeshub.example"}}
    return {"config_service": config, "filters": {}, **extra}


async def test_date_and_people_together_cite_only_records_inside_both() -> None:
    rows = {"a": _probe_row("a", T0 + DAY), "b": _probe_row("b", T0 - DAY), "c": _probe_row("c", T0 + DAY)}
    g = _probe_graph(rows, set(rows))
    state = _probe_state(**{TURN_TIME_RANGE_STATE_KEY: WIN})
    with patch("app.agents.actions.knowledge_graph.ops.turn_people.ids_by_turn_people", AsyncMock(return_value={"a", "b"})):
        refs = await cite_listed_records(state, g, "org-1", {"a": "x", "b": "y", "c": "z"})
    assert set(refs) == {"a"}


async def test_a_record_with_no_source_date_is_not_cited_under_dates() -> None:
    rows = {"a": _probe_row("a", T0 + DAY), "nodate": _probe_row("nodate", None), "zero": _probe_row("zero", 0)}
    g = _probe_graph(rows, set(rows))
    refs = await cite_listed_records(_probe_state(**{TURN_TIME_RANGE_STATE_KEY: WIN}), g, "org-1", dict.fromkeys(rows, "f"))
    assert set(refs) == {"a"}


async def test_a_people_filter_with_no_org_in_state_cites_nothing() -> None:
    rows = {"a": _probe_row("a", T0 + DAY)}
    g = _probe_graph(rows, set(rows))
    state = _probe_state(filters=dict(PROBE_PEOPLE))  # no org / user info anywhere in state
    assert await cite_listed_records(state, g, "org-1", {"a": "x"}) == {}
    g.get_records_by_record_ids.assert_not_awaited()


async def test_the_api_listing_switch_still_cites_nothing_and_reads_nothing() -> None:
    g = _probe_graph({}, set())
    assert await cite_listed_records(_probe_state(**{LISTING_CITATIONS_OFF_KEY: True, TURN_TIME_RANGE_STATE_KEY: WIN}), g, "o", {"a": "x"}) == {}
    g.get_nodes_by_field_in.assert_not_awaited()


async def test_a_listing_of_200_rows_reads_dates_once() -> None:
    rows = {f"r{i}": _probe_row(f"r{i}", T0 + (DAY if i % 2 else -DAY)) for i in range(200)}
    g = _probe_graph(rows, set(rows))
    refs = await cite_listed_records(_probe_state(**{TURN_TIME_RANGE_STATE_KEY: WIN}), g, "org-1", dict.fromkeys(rows, "f"))
    assert set(refs) == {f"r{i}" for i in range(200) if i % 2}
    assert g.get_nodes_by_field_in.await_count == 1


async def test_concurrent_listings_on_one_state_cite_the_same_records() -> None:
    rows = {"a": _probe_row("a", T0 + DAY), "b": _probe_row("b", T0 - DAY)}
    g = _probe_graph(rows, set(rows))
    state = _probe_state(**{TURN_TIME_RANGE_STATE_KEY: WIN})
    out = await asyncio.gather(*(cite_listed_records(state, g, "org-1", {"a": "x", "b": "y"}) for _ in range(8)))
    assert all(set(r) == {"a"} for r in out)
    assert {r["id"] for r in state["tool_records"]} == {"a"}
    assert len({tuple(r.items()) for r in out}) == 1  # one Citation ID for the record


@pytest.mark.parametrize("seed", [1, 20261222, 384286490, 119160469, 703062556])
async def test_generated_worlds_cite_exactly_in_org_in_range_records(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(50):
        n = rng.randint(1, 40)
        rows, org = {}, set()
        for i in range(n):
            rid = f"r{i}"
            src = rng.choice([None, 0, T0 - DAY, T0, T0 + 5 * DAY, T0 + 10 * DAY, T0 + 11 * DAY])
            rows[rid] = _probe_row(rid, src)
            if rng.random() < 0.8:
                org.add(rid)
        window = rng.choice([None, WIN, {"source_created_after_ms": T0}, {"source_created_before_ms": T0 + 5 * DAY}])
        state = _probe_state(**({TURN_TIME_RANGE_STATE_KEY: window} if window else {}))
        refs = await cite_listed_records(state, _probe_graph(rows, org), "org-1", dict.fromkeys(rows, "f"))

        def inside(rid: str, rows: dict = rows, window: dict | None = window) -> bool:
            if window is None:
                return True
            v = rows[rid].get("sourceCreatedAtTimestamp")
            if not v:
                return False
            lo, hi = window.get("source_created_after_ms"), window.get("source_created_before_ms")
            return (lo is None or v >= lo) and (hi is None or v <= hi)

        assert set(refs) == {r for r in rows if r in org and inside(r)}, (seed, window, rows, org, refs)
