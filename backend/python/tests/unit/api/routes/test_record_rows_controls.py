"""Negative controls for the record rows gates (and the projection of extension fields): each plant breaks the engine the
way a past design or a likely regression would, and the gate it names must turn red. A gate that stays green under its
plant proves nothing."""

from __future__ import annotations

import asyncio
import random
from types import SimpleNamespace
from typing import Any

import pytest

from app import edition_services
from app.modules.record_rows import engine
from app.modules.record_rows.ext import NoRowsExt, RowsExtras
from tests.permissions.gen.proptest import random_world
from tests.permissions.graph import Namespace
from tests.support import record_rows_stores as stores
from tests.support.record_rows_checks import (
    ask,
    assert_matches_oracle,
    assert_twin_answers_equal,
    bodies,
    oracle_docs,
)
from tests.support.record_rows_world import RowsGraph, with_crowd
from tests.unit.api.routes import test_record_rows_route as route_tests

SEEDS = [0, 1, 2]


async def _oracle_gate() -> None:
    """The oracle check over a few seeds."""
    for seed in SEEDS:
        world = random_world(random.Random(seed))
        graph = RowsGraph(world)
        for user in world.users():
            for body in bodies(graph):
                await assert_matches_oracle(graph, user, body)


async def _twin_gate() -> None:
    """The hidden-crowd twins over a few seeds."""
    for seed in SEEDS:
        world = random_world(random.Random(seed))
        base = RowsGraph(world)
        for user in world.users():
            await assert_twin_answers_equal(base, RowsGraph(with_crowd(world, user, 200)), user, bodies(base))


async def test_the_gates_pass_unplanted() -> None:
    await _oracle_gate()
    await _twin_gate()


async def test_plant_1_records_not_indexed_kept_turns_the_oracle_gate_red(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "is_searchable_record", lambda _row: True)
    monkeypatch.setattr(RowsGraph, "copies_indexed_only", False)  # the engine's own check is the one tested
    with pytest.raises(AssertionError):
        await _oracle_gate()


async def test_plant_3_counting_what_the_listing_names_turns_the_oracle_and_twin_gates_red(monkeypatch: pytest.MonkeyPatch) -> None:
    async def admit_all(self: RowsGraph, user_key: str, org_id: str, node_ids: list[str], virtual_record_ids: list[str],
                        **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [self._row(r) for r in node_ids if r in self.records]

    monkeypatch.setattr(RowsGraph, "_kh_v3_accessible_rows", admit_all)
    with pytest.raises(AssertionError):
        await _oracle_gate()
    with pytest.raises(AssertionError):
        await _twin_gate()


async def test_plant_4_group_keys_from_an_org_wide_source_turn_the_twin_gate_red(monkeypatch: pytest.MonkeyPatch) -> None:
    """A group key read from every record of the document (as an org-wide value index holds them), not the row's own."""
    current: dict[str, RowsGraph] = {}
    real_ask = engine.compute_rows

    async def ask_noting_graph(graph: RowsGraph, *a: Any, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
        current["graph"] = graph
        return await real_ask(graph, *a, **kw)

    def org_wide_mime(doc: dict[str, Any]) -> str | None:
        copies = sorted((rid, p) for rid, p in current["graph"].records.items() if p["virtualRecordId"] == doc["virtualRecordId"])
        return copies[0][1].get("mimeType")

    monkeypatch.setattr("tests.support.record_rows_checks.compute_rows", ask_noting_graph)
    monkeypatch.setitem(engine.GROUP_KEYS, "mimeType", org_wide_mime)
    with pytest.raises(AssertionError):
        await _twin_gate()


class _TagExt(NoRowsExt):
    """An extension filter on a field the record stores (``editionFields``)."""

    def filter_keys(self) -> frozenset[str]:
        return frozenset({"tag"})

    def projection_fields(self, extras: RowsExtras) -> frozenset[str]:
        return frozenset({"editionFields"})

    def admit(self, rows: Any, extras: RowsExtras) -> list[Any]:  # noqa: ANN401
        want = extras.filters.get("tag")
        if want is None:
            return list(rows)
        return [r for r in rows if (r.get("editionFields") or {}).get("tag") == want]


def _tagged_graph() -> tuple[RowsGraph, str, set[str]]:
    world = random_world(random.Random(0))
    graph = RowsGraph(world)
    user = "u2"
    docs = oracle_docs(graph, user, {})
    tagged = {d["_key"] for i, d in enumerate(sorted(docs.values(), key=lambda d: d["_key"])) if i % 2 == 0}
    for rid in tagged:
        graph.records[rid]["editionFields"] = {"tag": "keep"}
    return graph, user, tagged


async def _projection_gate(ext: _TagExt) -> None:
    graph, user, tagged = _tagged_graph()
    answer = await ask(graph, user, {"filters": {"tag": "keep"}, "limit": 200}, ext=ext)
    assert answer["total"] == len(tagged) > 0
    assert {r["recordId"] for r in answer["rows"]} == tagged


async def test_an_extension_filter_reads_the_fields_it_names_and_only_narrows() -> None:
    await _projection_gate(_TagExt())


async def test_plant_6_dropping_the_extension_fields_from_the_projection_turns_the_filter_gate_red(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_TagExt, "projection_fields", lambda self, extras: frozenset())
    with pytest.raises(AssertionError):
        await _projection_gate(_TagExt())


def _failing_filter_gate(monkeypatch: pytest.MonkeyPatch, ext: NoRowsExt) -> None:
    """An extension filter whose read fails: one 503, never a total of 0."""
    monkeypatch.setattr(route_tests.route, "DEADLINE_SECONDS", 0.6)
    monkeypatch.setattr(route_tests.route, "_MARGIN", 0.1)
    monkeypatch.setattr(edition_services, "record_rows_ext", lambda: ext)
    graph = RowsGraph(route_tests.WORLD)
    response = route_tests._post(route_tests._client(graph), "session", {"filters": {"tag": "keep"}})
    assert response.status_code == 503 and response.json()["error"] == "unavailable", response.text


class _ReadFails(_TagExt):
    def admit(self, rows: Any, extras: RowsExtras) -> list[Any]:  # noqa: ANN401
        raise ConnectionError("the field store is down")


class _ReadFailsSilently(_TagExt):
    """Plant 2: the failed read admits nothing (as a row scope does), so the answer is a silent 0."""

    def admit(self, rows: Any, extras: RowsExtras) -> list[Any]:  # noqa: ANN401
        return []


def test_a_failing_extension_filter_read_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _failing_filter_gate(monkeypatch, _ReadFails())


def test_plant_2_a_filter_read_that_fails_into_zero_turns_the_failure_gate_red(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(AssertionError):
        _failing_filter_gate(monkeypatch, _ReadFailsSilently())


def _timing_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route_tests.route, "DEADLINE_SECONDS", 0.6)
    monkeypatch.setattr(route_tests.route, "_MARGIN", 0.1)
    for graph, what in ((RowsGraph(route_tests.WORLD, faults={"get_user_by_user_id"}), "early"),
                        (RowsGraph(route_tests.WORLD, delay=0.25), "late")):
        response, elapsed, offset = route_tests.answer_once(monkeypatch, graph, {})
        assert response.status_code == 503
        route_tests.assert_at_the_deadline(0.6, elapsed, offset, what)


def test_the_timing_gate_passes_unplanted(monkeypatch: pytest.MonkeyPatch) -> None:
    _timing_gate(monkeypatch)


def test_plant_5_answering_a_failure_when_found_turns_the_timing_gate_red(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr(route_tests.route, "asyncio", SimpleNamespace(wait_for=asyncio.wait_for, sleep=no_wait))
    with pytest.raises(AssertionError):
        _timing_gate(monkeypatch)


def test_the_store_twins_read_a_records_own_page_without_the_worlds_prefix_and_no_other_link() -> None:
    """The prefix leaves the link of the world's own record only: a link into the other world, or to another record,
    stays a difference, and the message names the key."""
    one, two = Namespace("w1"), Namespace("w2")

    def answer(ns: Namespace, linked: str) -> list[dict[str, Any]]:
        return stores.localized(ns, [{"asOf": 1, "rows": [{"recordId": ns.id("r"), "webUrl": f"/record/{linked}"}], "nextCursor": None}])

    base = answer(one, one.id("r"))
    assert answer(two, two.id("r")) == base
    for linked in (one.id("r"), two.id("hidden")):
        moved = answer(two, linked)
        assert moved != base
        assert [d.split(":")[0] for d in stores.differing(base, moved)] == ["page 0 row 0 webUrl"]


async def test_the_store_twins_refuse_a_seed_without_hidden_records(monkeypatch: pytest.MonkeyPatch) -> None:
    """A twin that is its own world would pass whatever the store answers."""
    monkeypatch.setattr(stores, "with_crowd", lambda world, _user, _size: world)
    with pytest.raises(AssertionError, match="too few hidden records"):
        await stores.store_conformance(None, None, [0])
