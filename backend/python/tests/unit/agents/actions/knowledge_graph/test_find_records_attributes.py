"""``find_records`` on attribute catalog keys, end to end over the real engine and a fake graph: the exact total of the
target question, one answer for a key the asker cannot see whatever the reason, the lazy holder check, ``describe`` with
at most ten values in the asker's scope, the hint when a value matched nothing, and the labelled lines."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import record_attributes as ra
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.config.constants.arangodb import Connectors
from app.models import entities
from app.modules.agents.privacy.ledger import UNNAMED_STATE_KEY
from app.modules.attributes import catalog_store as catalog_store_module
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.claims import Unreadable, encode_map, unreadable
from app.modules.attributes.coverage import (
    BUILDING,
    INDEXED,
    CoverageStore,
    CoverageUnreadable,
)
from app.modules.attributes.definition import (
    ANY_SOURCE,
    ORG_SCOPE,
    AttributeType,
    Visibility,
)
from app.modules.record_index import lookup as lookup_module
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from app.utils.clock import use_clock, use_monotonic
from tests.support.catalog_seal_cases import v1_build
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.log_capture import assert_text_free, logged_line
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state
from tests.unit.modules.attributes.fixtures import v1_store_c2c731c5 as frozen
from tests.unit.modules.retrieval.test_record_query_attributes import (
    CONTEXT,
    DEFS,
    JIRA,
    NOW,
    POINTS,
    SEVERITY,
    SHIP,
    TEAMS,
    FakeProvider,
    _day,
    _definition,
    _row,
)


@pytest.fixture(autouse=True)
def _jira_writes_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """These questions ask about a Jira connector whose values are written: its keys answer only while it is listed."""
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))


RESTRICTED = _definition(f"{JIRA}/customfield_1", "Salary band", AttributeType.KEYWORD, visibility=Visibility.RESTRICTED)
HIDDEN = _definition("hidden/customfield_2", "Codename", AttributeType.KEYWORD)
UNHELD = _definition(f"{JIRA}/customfield_3", "Escalation team", AttributeType.KEYWORD)
EVERY = [*DEFS.values(), RESTRICTED, HIDDEN, UNHELD]


def _indexed(definitions: Any) -> Any:  # noqa: ANN401
    """A coverage reader that says every connector key of ``definitions`` is ``indexed``."""
    every = list(definitions)

    async def load(connector_id: str) -> dict[str, str]:
        return {d.key: INDEXED for d in every if d.connector_id == connector_id}

    return load


def _catalog(view: Any, every: Any, coverage: Any = None) -> ra.Catalog:  # noqa: ANN401
    every = list(every)
    return ra.Catalog(view, every, coverage or _indexed(every))


def _world() -> list[dict[str, Any]]:
    many = [_row(10 + i, {SEVERITY: f"S{i}", TEAMS: ["Web"]}, due=_day("2026-12-25")) for i in range(14)]
    return [
        _row(1, {SEVERITY: "High", POINTS: 3, TEAMS: ["Web"], RESTRICTED.key: "B4"}, due=_day("2026-12-01")),
        _row(2, {SEVERITY: "High", POINTS: 5}, due=_day("2026-12-25")),
        _row(3, {SEVERITY: "Low", POINTS: 8}, due=_day("2026-12-19"), priority="LOW"),
        _row(4, {SEVERITY: "High"}, due=_day("2026-12-19")),  # unreadable
        _row(5, None, due=_day("2026-12-18")),
        *many,
    ]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    provider = FakeProvider(_world())
    readable = {r["_key"] for r in provider.rows} - {"r004"}

    async def admitted(_provider: object, _context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in readable)

    coverage: dict[str, Any] = {"loads": [], "states": None, "error": None}

    async def load(connector_id: str) -> dict[str, str]:
        coverage["loads"].append(connector_id)
        if coverage["error"] is not None:
            raise coverage["error"]
        if coverage["states"] is not None:
            return dict(coverage["states"])
        return {d.key: INDEXED for d in EVERY if d.connector_id == connector_id}

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        return _catalog(attr.visible(EVERY, context.app_ids), EVERY, load)

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    monkeypatch.setattr(op, "load_catalog", catalog)
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=CONTEXT))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    monkeypatch.setattr(op, "remember_record_ids", MagicMock())
    monkeypatch.setattr(op, "note_retrieved_by", MagicMock())
    monkeypatch.setattr(op, "_caller_note", AsyncMock(return_value=""))
    state = _state()
    state["graph_provider"] = provider
    state["current_time"] = "2026-12-20T10:00:00+00:00"
    state["timezone"] = "UTC"
    return {"state": state, "provider": provider, "coverage": coverage}


async def _find(world: dict[str, Any], **kw: Any) -> tuple[bool, str]:  # noqa: ANN401
    with use_clock(NOW):
        return await op.execute_find_records(world["state"], **kw)


async def test_high_priority_tickets_past_due_are_an_exact_count_of_readable_records(world: dict[str, Any]) -> None:
    ok, text = await _find(world, where=[{"field": "priority", "in": ["HIGH"]}, {"field": "due", "to": "today-1d"}],
                           limit=0)
    assert ok and text.splitlines()[0] == "Total: 2 matching records you can open (exact)"  # r001, r005
    assert "Relative dates read at 2026-12-20" in text
    ok, text = await _find(world, where=[{"field": "priority", "in": ["HIGH"]}, {"field": "due", "to": "today-1d"},
                                         {"field": SEVERITY, "in": ["High"]}])
    assert ok and text.splitlines()[0] == "Total: 1 matching records you can open (exact)"
    assert f"{SEVERITY} is Severity (keyword)" in text and "Issue 1" in text


@pytest.mark.parametrize("key", [RESTRICTED.key, HIDDEN.key, UNHELD.key, f"{JIRA}/customfield_404"])
async def test_a_key_the_asker_cannot_see_is_one_answer_whatever_the_reason(world: dict[str, Any], key: str) -> None:
    ok, text = await _find(world, where=[{"field": key, "in": ["B4"]}])
    assert not ok and text == str(attr.UnknownAttribute(key))
    assert await _find(world, describe=[key]) == (False, str(attr.UnknownAttribute(key)))
    ok, text = await _find(world, describe=["salary band"])
    assert ok and 'No attribute named like "salary band"' in text
    assert "B4" not in text and "Salary" not in text and "Codename" not in text


async def test_the_holder_check_reads_one_record_and_is_skipped_when_a_match_proves_it(world: dict[str, Any]) -> None:
    provider: FakeProvider = world["provider"]
    await _find(world, where=[{"field": SEVERITY, "in": ["High"]}])
    assert len(provider.pushed) == 1  # the matches prove the key is held
    provider.pushed.clear()
    ok, text = await _find(world, where=[{"field": POINTS, "from": 100}])
    assert ok and "Total: 0 " in text
    probes = [p for p in provider.pushed if p.get("attributes", [{}])[0].get("needle") == f'"{POINTS}":']
    assert len(probes) == 2  # the query, then one capped probe of the whole scope


async def test_describe_finds_an_attribute_by_name_and_shows_at_most_ten_values_in_scope(world: dict[str, Any]) -> None:
    ok, text = await _find(world, describe=["severity"])
    assert ok and 'Attributes named like "severity"' in text
    line = next(ln for ln in text.splitlines() if ln.startswith("- Severity"))
    assert f"key {SEVERITY}" in line and "17 records you can open hold a value" in line
    assert line.count("(") == 11  # one "(keyword, from ...", then ten values with their counts
    assert "High (2)" in line  # r004's value is unreadable
    assert "Salary band" not in text and "Codename" not in text


async def test_describe_of_a_key_counts_over_the_matches(world: dict[str, Any]) -> None:
    ok, text = await _find(world, where=[{"field": "priority", "in": ["HIGH"]}], describe=[POINTS])
    assert ok and "Story points (number, from Jira" in text and "2 matches hold a value" in text
    assert "from 3 to 5" in text


@pytest.mark.parametrize("asked", [
    {"describe": ["severity"]},
    {"where": [{"field": SEVERITY, "in": ["high"]}]},  # the hint: the values that exist
    {"group_by": {"field": SEVERITY}},
    {"where": [{"field": SEVERITY, "from": 1}]},  # refused, by the field's label and type
])
async def test_what_the_query_tells_marks_sources_the_answer_does_not_name(
    world: dict[str, Any], asked: dict[str, Any],
) -> None:
    await _find(world, **asked)
    assert world["state"][UNNAMED_STATE_KEY] is True


async def test_a_value_that_matched_nothing_lists_the_values_that_exist(world: dict[str, Any]) -> None:
    ok, text = await _find(world, where=[{"field": SEVERITY, "in": ["high"]}])
    assert ok and "Total: 0 " in text
    assert "Values of Severity on records you can open (matched exactly, case included): High (2)" in text


async def test_a_key_used_against_its_type_is_refused_after_one_holder_probe_and_before_the_query(
    world: dict[str, Any],
) -> None:
    ok, text = await _find(world, where=[{"field": SEVERITY, "from": 3}])
    assert not ok and '"in"' in text
    # The probe alone: one capped read for a holder of the key, never the query itself.
    assert [p["attributes"] for p in world["provider"].pushed] == [
        [{"needle": f'"{SEVERITY}":', "values": [], "chunk": None}]]


NONEXISTENT = f"{JIRA}/customfield_404"
#: Every way a query can use a key; each misuse of a key the asker cannot see must answer as a key that does not exist.
USES: list[dict[str, Any]] = [
    {"where": [{"field": "<k>", "in": ["B4"]}]},
    {"where": [{"field": "<k>", "missing": True}]},
    {"where": [{"field": "<k>", "missing": False}]},
    {"where": [{"field": "<k>", "from": 3}]},
    {"where": [{"field": "<k>", "to": "today-1d"}]},
    {"where": [{"field": "<k>", "from": "2026-01-01", "to": "2026-12-31"}]},
    {"where": [{"not": {"field": "<k>", "in": ["B4"]}}]},
    {"where": [{"any_of": [{"field": "<k>", "from": 1}, {"field": "priority", "in": ["HIGH"]}]}]},
    {"group_by": {"field": "<k>"}},
    {"aggregate": {"op": "sum", "field": "<k>"}},
    {"aggregate": {"op": "avg", "field": "<k>"}},
    {"describe": ["<k>"]},
    {"where": [{"field": "priority", "in": ["HIGH"]}], "describe": ["<k>"]},
]
#: Keys the asker cannot see, of every type a misuse message would name.
UNSEEN = [
    RESTRICTED,
    HIDDEN,
    UNHELD,
    _definition(f"{JIRA}/customfield_5", "Hidden points", AttributeType.NUMBER),
    _definition(f"{JIRA}/customfield_6", "Hidden day", AttributeType.DATE),
    _definition(f"{JIRA}/customfield_7", "Hidden notes", AttributeType.TEXT),
]


def _use(use: dict[str, Any], key: str) -> dict[str, Any]:
    return json.loads(json.dumps(use).replace('"<k>"', json.dumps(key)))


@pytest.mark.parametrize("use", USES, ids=lambda u: json.dumps(u)[:60])
@pytest.mark.parametrize("unseen", UNSEEN, ids=lambda d: f"{d.type.value}-{d.label}")
async def test_every_use_of_a_key_the_asker_cannot_see_answers_as_a_missing_key(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, use: dict[str, Any], unseen: Any,  # noqa: ANN401
) -> None:
    # Held only by a record the asker cannot read.
    world["provider"].rows.append(_row(99, {unseen.key: 7}, due=_day("2026-12-01")))

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        every = [*EVERY, *UNSEEN[3:]]
        return _catalog(attr.visible(every, context.app_ids), every)

    monkeypatch.setattr(op, "load_catalog", catalog)
    hidden = await _find(world, **_use(use, unseen.key))
    missing = await _find(world, **_use(use, NONEXISTENT))
    assert hidden[0] is missing[0] is False
    assert hidden[1].replace(unseen.key, "<k>") == missing[1].replace(NONEXISTENT, "<k>")
    assert unseen.label not in hidden[1] and unseen.type.value not in hidden[1].replace(unseen.key, "")


async def test_an_unreadable_catalog_is_an_error_never_an_empty_answer(world: dict[str, Any],
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(op, "load_catalog", AsyncMock(side_effect=ra.CatalogUnreadable("down")))
    assert await _find(world, where=[{"field": SEVERITY, "in": ["High"]}]) == (False, ra.CATALOG_UNREADABLE_MSG)
    ok, text = await _find(world, describe=["severity"])
    assert ok and ra.LOOKUP_UNAVAILABLE in text


async def test_rows_show_values_by_label_and_never_a_claim_map(world: dict[str, Any]) -> None:
    ok, text = await _find(world, where=[{"field": TEAMS, "in": ["Web"]}, {"field": "priority", "in": ["HIGH"]}],
                           limit=3)
    assert ok and "Teams" in text and "sourceAttributes" not in text and "B4" not in text


def test_the_find_records_definition_offers_keys_and_relative_dates_within_budget() -> None:
    from app.agent_loop_lib.core.tokens import count_schema_tokens
    from tests.unit.agents.actions.knowledge_graph.test_find_records_surface import (
        FIND_RECORDS,
        _build,
    )

    _, _, served = _build(record_query=True)
    (tool,) = [t for t in served if t.name == FIND_RECORDS]
    assert "today-1d" in tool.description and "missing" in tool.description
    assert count_schema_tokens([tool.to_schema()]) <= 2_000


async def test_describe_by_name_shows_at_most_five_attributes_each_held_by_a_readable_record(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = [_definition(f"{JIRA}/customfield_6{i}", f"Region {i}", AttributeType.KEYWORD) for i in range(7)]
    world["provider"].rows.append(_row(98, {d.key: "EU" for d in names}, due=_day("2026-12-01")))
    readable = {r["_key"] for r in world["provider"].rows} - {"r004"}

    async def admitted(_provider: object, _context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in readable)

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        every = [*EVERY, *names]
        return _catalog(attr.visible(every, context.app_ids), every)

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    monkeypatch.setattr(op, "load_catalog", catalog)
    ok, text = await _find(world, describe=["region"])
    assert ok and len([ln for ln in text.splitlines() if ln.startswith("- Region")]) == 5


async def test_describe_by_name_never_shows_an_attribute_no_readable_record_holds(world: dict[str, Any]) -> None:
    world["provider"].rows.append(_row(97, {UNHELD.key: "Tier 2"}, due=_day("2026-12-01")))  # not readable
    ok, text = await _find(world, describe=["escalation team"])
    assert ok and 'No attribute named like "escalation team" on records you can open.' in text
    assert "Escalation team (" not in text and UNHELD.key not in text and "Tier 2" not in text


async def test_a_key_still_being_read_is_not_shown_on_records_that_do_not_name_it(world: dict[str, Any]) -> None:
    """While a key is not ``indexed`` it is unknown on every readable record of its connector. Unknown is no evidence a
    readable record holds it: only an unreadable one does, so it answers as a key that does not exist, its label and
    type unsaid, on every path (a condition, a misuse of its type, describe by key and by name)."""
    world["provider"].rows.append(_row(97, {UNHELD.key: "Tier 2"}, due=_day("2026-12-01")))  # not readable
    world["coverage"]["states"] = dict.fromkeys(DEFS, INDEXED) | {UNHELD.key: BUILDING}
    unknown = str(attr.UnknownAttribute(UNHELD.key))
    for args in ({"where": [{"field": UNHELD.key, "in": ["Tier 2"]}]}, {"where": [{"field": UNHELD.key, "from": 1}]},
                 {"group_by": {"field": UNHELD.key}}, {"aggregate": {"op": "sum", "field": UNHELD.key}},
                 {"where": [{"field": "priority", "in": ["HIGH"]}], "describe": [UNHELD.key]},
                 {"describe": [UNHELD.key]}):
        assert await _find(world, **args) == (False, unknown), args
    ok, text = await _find(world, describe=["escalation team"])
    assert ok and "Escalation team (" not in text and UNHELD.key not in text


async def test_a_key_still_being_read_is_shown_once_a_readable_record_names_it(world: dict[str, Any]) -> None:
    world["provider"].rows[1] = _row(2, {SEVERITY: "High", UNHELD.key: "Tier 2"}, due=_day("2026-12-25"))
    world["coverage"]["states"] = dict.fromkeys(DEFS, INDEXED) | {UNHELD.key: BUILDING}
    ok, text = await _find(world, where=[{"field": UNHELD.key, "in": ["Tier 2"]}], limit=0)
    assert ok and "Escalation team is not known yet" in text, text


async def test_a_key_still_being_read_is_shown_once_a_readable_record_names_it_by_an_extracted_claim(
    world: dict[str, Any],
) -> None:
    draft = {"x@1": {UNHELD.key: [{"v": "Tier 2", "c": 0.9, "x": "x@1", "r": "draft", "cr": ""}]}}
    world["provider"].rows[1] = _row(2, {SEVERITY: "High"}, due=_day("2026-12-25"), extracted=draft)
    world["coverage"]["states"] = dict.fromkeys(DEFS, INDEXED) | {UNHELD.key: BUILDING}
    ok, text = await _find(world, describe=[UNHELD.key])
    assert ok and "Escalation team (keyword" in text, text


def _building_catalog() -> ra.Catalog:
    async def load(connector_id: str) -> dict[str, str]:
        return {d.key: INDEXED for d in EVERY if d.connector_id == connector_id} | {UNHELD.key: BUILDING}

    return _catalog(attr.visible(EVERY, CONTEXT.app_ids), EVERY, load)


def _probe_args() -> dict[str, Any]:
    return {"apps": None, "anchor": None, "correlation_id": "", "deadline": None}


async def test_a_holder_probe_of_a_key_still_being_read_pushes_its_key_needle(world: dict[str, Any]) -> None:
    """The probe wants a readable record whose claims name the key, so the store keeps only records whose claim text
    holds the key, whatever the key's coverage: a key not ``indexed`` must not turn the probe into a scan of every
    readable record of its connector."""
    world["provider"].rows.append(_row(97, {UNHELD.key: "Tier 2"}, due=_day("2026-12-01")))  # not readable
    held = await ra.probe(world["state"], CONTEXT, _building_catalog(), UNHELD.key, **_probe_args())
    assert (held.held, held.complete) == (False, True)
    needle = {"needle": f'"{UNHELD.key}":', "values": [], "chunk": None}
    assert world["provider"].pushed and all(p.get("attributes") == [needle] for p in world["provider"].pushed)


async def test_a_holder_probe_of_a_batch_with_a_key_still_being_read_pushes_every_key_needle(
    world: dict[str, Any],
) -> None:
    held, finished = await ra.held_keys(world["state"], CONTEXT, _building_catalog(), [UNHELD.key, SEVERITY],
                                        **_probe_args())
    assert (held, finished) == ({SEVERITY}, True)
    first = world["provider"].pushed[0]
    assert first["any_attributes"] == [[{"needle": n, "values": [], "chunk": None}
                                        for n in sorted([f'"{SEVERITY}":', f'"{UNHELD.key}":'])]]


async def test_a_probe_of_a_building_key_reads_no_record_that_does_not_name_it(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = FakeProvider([_row(1000 + i, {SEVERITY: "High"}, due=_day("2026-12-01")) for i in range(1_000)])
    provider.rows.append(_row(99, {UNHELD.key: "Tier 2"}, due=_day("2026-12-01")))  # the only holder, not readable
    readable = {r["_key"] for r in provider.rows} - {"r099"}

    async def admitted(_provider: object, _context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in readable)

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    read: list[int] = []
    scan = provider.get_record_query_candidates

    async def counted(org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        found = await scan(org_id, **kw)
        read.append(len(found.keys))
        return found

    provider.get_record_query_candidates = counted
    world["state"]["graph_provider"] = provider
    with pytest.raises(attr.UnknownAttribute):
        await ra.require_held(world["state"], CONTEXT, _building_catalog(), [UNHELD.key], apps=None, anchor=None,
                              correlation_id="")
    assert sum(read) == 1, read


async def test_describe_and_the_value_hint_count_inside_the_turns_dates_and_visibility_does_not(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The summaries are counted over the question's matches, which keep to the turn's dates; a key is visible whatever
    the dates, so the holder check reads the whole scope."""
    window = {"source_updated_after_ms": NOW - 2}
    world["state"][TURN_TIME_RANGE_STATE_KEY] = window
    seen: list[tuple[tuple[str, ...], dict[str, int] | None, bool]] = []  # (describe, window, a visibility probe)
    real = ra.run_record_query

    async def spy(provider: Any, context: Any, query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
        seen.append((tuple(query.describe), query.turn_window, bool(kw.get("until_deadline"))))
        return await real(provider, context, query, **kw)

    monkeypatch.setattr(ra, "run_record_query", spy)
    assert (await _find(world, where=[{"field": "priority", "in": ["HIGH"]}], describe=[POINTS]))[0]
    assert (await _find(world, where=[{"field": SEVERITY, "in": ["Nope"]}]))[0]
    summaries = {keys: w for keys, w, probe in seen if not probe}
    assert summaries == {(POINTS,): window, (SEVERITY,): window}, seen
    assert all(w is None for _, w, probe in seen if probe) and any(probe for *_, probe in seen), seen


async def test_a_multi_select_matches_on_any_of_its_values(world: dict[str, Any]) -> None:
    world["provider"].rows[1] = _row(2, {TEAMS: ["Core", "Data", "Web"]}, due=_day("2026-12-01"))
    for value in ("Core", "Data"):
        ok, text = await _find(world, where=[{"field": TEAMS, "in": [value]}], limit=0)
        assert ok and text.splitlines()[0] == "Total: 1 matching records you can open (exact)", (value, text)


def _hidden_holders(world: dict[str, Any], n: int) -> None:
    world["provider"].rows.extend(_row(700 + i, {UNHELD.key: "Tier 2"}, due=_day("2026-12-01")) for i in range(n))


#: Hidden holders of a key: none, some, and more than the candidate ceiling an ordinary query stops at (lowered to 4).
HIDDEN_VOLUMES = [0, 30, 100]


def _ceiling_lowered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "CANDIDATE_CEILING_FACTOR", 4)


@pytest.mark.parametrize("hidden", HIDDEN_VOLUMES)
async def test_how_many_hidden_records_hold_a_key_never_changes_the_answer(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, hidden: int,
) -> None:
    _ceiling_lowered(monkeypatch)
    _hidden_holders(world, hidden)
    for use in ({"where": [{"field": "<k>", "missing": True}]}, {"where": [{"field": "<k>", "from": 1}]},
                {"describe": ["<k>"]}):
        assert await _find(world, **_use(use, UNHELD.key)) == (False, str(attr.UnknownAttribute(UNHELD.key)))


class _Ticks:
    """A deadline clock that moves only when the test says so."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


async def test_a_probe_the_deadline_stops_says_it_did_not_finish_caches_nothing_and_probes_again(
    world: dict[str, Any],
) -> None:
    _hidden_holders(world, 3)
    ticks, provider = _Ticks(), world["provider"]
    scans = provider.get_record_query_candidates

    async def slow(org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        ticks.now += engine.DEADLINE_SECONDS  # every read of candidates uses up the whole deadline
        return await scans(org_id, **kw)

    provider.get_record_query_candidates = slow
    expected = (False, ra.NOT_FOUND_IN_SCOPE_MSG.format(key=UNHELD.key))
    with use_monotonic(ticks):
        assert await _find(world, where=[{"field": UNHELD.key, "missing": True}]) == expected
        read = len(provider.pushed)
        assert await _find(world, where=[{"field": UNHELD.key, "missing": True}]) == expected
    assert len(provider.pushed) == 2 * read  # nothing remembered: the second question probes again


async def test_every_probe_of_a_question_ends_within_its_one_deadline(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks, ends, starts = _Ticks(), [], []
    run = engine.run_record_query
    question_deadline = ra.question_deadline

    def started() -> float:
        starts.append(ticks.now)
        return question_deadline()

    async def timed(*a: Any, **kw: Any) -> Any:  # noqa: ANN401
        ends.append(ticks.now + kw["deadline_seconds"])
        ticks.now += 3  # each read takes a while
        return await run(*a, **kw)

    monkeypatch.setattr(op, "question_deadline", started)
    monkeypatch.setattr(op, "run_record_query", timed)
    monkeypatch.setattr(ra, "run_record_query", timed)
    _hidden_holders(world, 30)
    with use_monotonic(ticks):
        ok, text = await _find(world, where=[{"field": SEVERITY, "missing": True}, {"field": POINTS, "missing": True}],
                               group_by={"field": TEAMS}, describe=[SEVERITY, "story"])
    assert ok, text
    assert len(starts) == 1 and len(ends) >= 4
    assert max(ends) <= starts[0] + engine.DEADLINE_SECONDS


@pytest.mark.parametrize(("holders", "named", "unknown", "complete"), [
    (0, 0, 0, True), (0, 0, 0, False), (1, 1, 0, False), (0, 1, 1, False), (1, 1, 0, True),
    (0, 0, 3, True), (0, 0, 3, False),  # unknown alone is no holder: the key may be unknown on every record
])
async def test_only_a_check_that_decided_every_candidate_says_no_record_holds_a_key(
    monkeypatch: pytest.MonkeyPatch, holders: int, named: int, unknown: int, complete: bool,
) -> None:
    summary = attr.AttributeSummary(UNHELD.key)
    summary.holders, summary.unknown = holders, unknown

    async def ended(*_a: Any, **_kw: Any) -> ra.Holders:  # noqa: ANN401
        return ra.Holders(summary, complete=complete, approximate=False, named=named)

    monkeypatch.setattr(ra, "probe", ended)
    catalog = _catalog({UNHELD.key: UNHELD}, [UNHELD])
    check = ra.require_held({}, CONTEXT, catalog, [UNHELD.key], apps=None, anchor=None, correlation_id="")
    if holders or named:
        await check
        return
    with pytest.raises(attr.UnknownAttribute if complete else ra.NotFoundInScope) as raised:
        await check
    assert complete or not isinstance(raised.value, attr.UnknownAttribute)


@pytest.mark.parametrize("hidden", HIDDEN_VOLUMES)
async def test_a_probe_reads_candidates_until_they_run_out_whatever_their_number(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, hidden: int,
) -> None:
    _ceiling_lowered(monkeypatch)
    _hidden_holders(world, hidden)
    held = await ra.probe(world["state"], CONTEXT, _catalog({UNHELD.key: UNHELD}, [UNHELD]), UNHELD.key, apps=None,
                          anchor=None, correlation_id="", deadline=None)
    assert (held.held, held.complete) == (False, True)


@pytest.mark.parametrize("hidden", HIDDEN_VOLUMES[1:])
async def test_hidden_holders_newer_than_a_readable_one_never_change_the_answer_or_the_rows_read(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, hidden: int,
) -> None:
    """Twin worlds that differ only in how many records the asker cannot read hold the key, all newer than the one the
    asker reads: the same answer, from the same rows read."""
    _ceiling_lowered(monkeypatch)
    provider = world["provider"]
    provider.rows[0] = {**_row(1, {UNHELD.key: "Tier 1"}, due=_day("2026-12-01")), "updatedAt": NOW - 10**9}
    read: list[str] = []
    rows = provider.get_record_query_rows

    async def counted(org_id: str, *, admitted: Any, **kw: Any) -> Any:  # noqa: ANN401
        record_ids = list(admitted.ids)
        read.extend(record_ids)
        return await rows(org_id, admitted=admitted, **kw)

    provider.get_record_query_rows = counted

    async def ask() -> tuple[list[tuple[bool, str]], list[str]]:
        read.clear()
        answers = [await _find(world, **_use(use, UNHELD.key)) for use in (
            {"where": [{"field": "<k>", "missing": True}], "limit": 0}, {"group_by": {"field": "<k>"}},
            {"describe": ["<k>"]}, {"describe": ["escalation team"]})]
        return answers, sorted(read)

    alone = await ask()
    assert all(ok for ok, _ in alone[0]), alone[0]
    _hidden_holders(world, hidden)
    assert await ask() == alone


OLD_PROJECT = "5f2c1a0e-9d43-4b7e-8a61-0c3d2e4f6a7b"


@pytest.mark.parametrize("hidden", [30, 1000])
async def test_narrowing_the_question_finds_a_key_the_whole_scope_check_ran_out_of_time_for(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, hidden: int,
) -> None:
    context = EntityAccessContext(
        org_id="org", user_key="u", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({JIRA, "zd"}),
        record_group_ids=frozenset({"proj", OLD_PROJECT}), app_names={JIRA: "Jira", "zd": "Zendesk"},
    )
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=context))
    provider, ticks = world["provider"], _Ticks()
    provider.rows[0] = {**_row(1, {UNHELD.key: "Tier 1"}, due=_day("2026-12-01")), "recordGroupId": OLD_PROJECT,
                        "updatedAt": NOW - 10**9}
    _hidden_holders(world, hidden)
    scans = provider.get_record_query_candidates

    async def by_container(org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        found = await scans(org_id, **kw)
        groups = [set(g) for g in kw["pushdown"].get("containers", [])]
        by_id = {r["_key"]: r for r in provider.rows}
        found.keys[:] = [k for k in found.keys if all(by_id[k.id]["recordGroupId"] in g for g in groups)]
        ticks.now += len(found.keys)  # a second per candidate read
        return found

    provider.get_record_query_candidates = by_container
    missing = {"field": UNHELD.key, "missing": True}
    with use_monotonic(ticks):
        whole = await _find(world, where=[missing], limit=0)
        narrowed = await _find(world, where=[{"field": "container", "in": [OLD_PROJECT]}, missing], limit=0)
    assert whole == (False, ra.NOT_FOUND_IN_SCOPE_MSG.format(key=UNHELD.key))
    assert narrowed[0] and "Total: 0 matching records you can open (exact)" in narrowed[1].splitlines(), narrowed


async def test_a_probe_that_fails_to_read_is_a_failed_query_never_a_missing_key(world: dict[str, Any]) -> None:
    scans = world["provider"].get_record_query_candidates

    async def failing(org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        if kw["pushdown"].get("attributes") or kw["pushdown"].get("any_attributes"):  # the holder checks' scans
            raise RuntimeError("graph unavailable")
        return await scans(org_id, **kw)

    world["provider"].get_record_query_candidates = failing
    for use in ({"where": [{"field": "<k>", "missing": True}]}, {"describe": ["<k>"]}, {"describe": ["escalation"]}):
        assert await _find(world, **_use(use, UNHELD.key)) == (False, op.LOOKUP_FAILED_MSG)


#: (asker's zone, request time, the asker's date then).
ZONES = [
    ("UTC", "2026-12-20T10:00:00+00:00", "2026-12-20"),
    ("America/Los_Angeles", "2026-12-20T10:00:00+00:00", "2026-12-20"),
    ("America/Los_Angeles", "2026-12-20T07:59:00+00:00", "2026-12-19"),  # 23:59 the evening before
    ("America/Los_Angeles", "2026-12-20T08:00:00+00:00", "2026-12-20"),  # midnight
    ("Asia/Kolkata", "2026-12-20T10:00:00+00:00", "2026-12-20"),
    ("Asia/Kolkata", "2026-12-20T18:29:00+00:00", "2026-12-20"),
    ("Asia/Kolkata", "2026-12-20T18:30:00+00:00", "2026-12-21"),
    ("Pacific/Kiritimati", "2026-12-20T10:00:00+00:00", "2026-12-21"),
]


@pytest.mark.parametrize("field", ["due", SHIP])
@pytest.mark.parametrize(("zone", "at", "today"), ZONES)
async def test_past_due_and_due_today_follow_the_askers_calendar_date(
    world: dict[str, Any], field: str, zone: str, at: str, today: str,
) -> None:
    day = dt.date.fromisoformat(today)
    days = {name: (day + dt.timedelta(days=shift)).isoformat() for name, shift in (("y", -1), ("t", 0), ("m", 1))}
    world["provider"].rows[:] = [_row(i, {SHIP: d}, due=_day(d)) for i, d in enumerate(days.values(), start=1)]
    world["state"].update(current_time=at, timezone=zone)

    async def total(cond: dict[str, Any]) -> str:
        ok, text = await op.execute_find_records(world["state"], where=[{"field": field, **cond}], limit=5)
        assert ok, text
        return text.splitlines()[0]

    assert await total({"to": "today-1d"}) == "Total: 1 matching records you can open (exact)"  # yesterday only
    assert await total({"from": "today", "to": "today"}) == "Total: 1 matching records you can open (exact)"
    assert await total({"from": "today"}) == "Total: 2 matching records you can open (exact)"  # inclusive from
    assert await total({"from": days["t"]}) == "Total: 2 matching records you can open (exact)"


async def test_a_time_keeps_the_askers_local_day(world: dict[str, Any]) -> None:
    # 22:00 and 01:00 in Los Angeles, on either side of the asker's midnight; "today" there began at 08:00 UTC.
    world["provider"].rows[:] = [_row(1, None), _row(2, None)]
    world["provider"].rows[0]["createdAt"] = _day("2026-12-20") + 6 * 3_600_000
    world["provider"].rows[1]["createdAt"] = _day("2026-12-20") + 9 * 3_600_000
    world["state"].update(current_time="2026-12-20T10:00:00+00:00", timezone="America/Los_Angeles")
    ok, text = await op.execute_find_records(world["state"], where=[{"field": "created", "from": "today"}], limit=5)
    assert ok and text.splitlines()[0] == "Total: 1 matching records you can open (exact)"
    assert '"record_id":"r002"' in text or "Issue 2" in text


SLOTS = ("in", "from", "group_by", "sum", "describe")


def _query(uses: list[tuple[str, str]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for slot, key in uses:
        if slot == "in":
            out.setdefault("where", []).append({"field": key, "in": ["x"]})
        elif slot == "from":
            out.setdefault("where", []).append({"field": key, "from": 3})
        elif slot == "group_by":
            out["group_by"] = {"field": key}
        elif slot == "sum":
            out["aggregate"] = {"op": "sum", "field": key}
        else:
            out.setdefault("describe", []).append(key)
    return out


#: Two keys in every pair of uses, in both orders (a slot that takes one key is not paired with itself).
PAIRS = [(a, b) for a in SLOTS for b in SLOTS if a != b or a in ("in", "from", "describe")]


@pytest.mark.parametrize(("first", "second"), PAIRS)
@pytest.mark.parametrize("unheld_first", [True, False])
async def test_which_key_an_error_names_never_tells_an_unheld_key_from_a_missing_one(
    world: dict[str, Any], first: str, second: str, unheld_first: bool,
) -> None:
    world["provider"].rows.append(_row(99, {UNHELD.key: "x"}, due=_day("2026-12-01")))  # held only by a hidden record
    other = f"{JIRA}/customfield_405"

    def uses(a: str) -> list[tuple[str, str]]:
        return [(first, a), (second, NONEXISTENT)] if unheld_first else [(first, NONEXISTENT), (second, a)]

    seen = await _find(world, **_query(uses(UNHELD.key)))
    missing = await _find(world, **_query(uses(other)))
    assert seen[0] is missing[0] is False
    assert seen[1].replace(UNHELD.key, "<A>") == missing[1].replace(other, "<A>")


async def test_describe_by_name_ranks_and_cuts_only_attributes_a_readable_record_holds(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _definition(f"{JIRA}/customfield_500", "Customer sales region code", AttributeType.KEYWORD)
    ghosts = [_definition(f"{JIRA}/customfield_6{i:02d}", f"Region {c}", AttributeType.KEYWORD)
              for i, c in enumerate("ABCDEF")]
    world["provider"].rows[0] = _row(1, {held.key: "EU"}, due=_day("2026-12-01"))
    world["provider"].rows.append(_row(99, {g.key: "x" for g in ghosts}, due=_day("2026-12-01")))  # hidden

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        every = [*EVERY, held, *ghosts]
        return _catalog(attr.visible(every, context.app_ids), every)

    monkeypatch.setattr(op, "load_catalog", catalog)
    ok, text = await _find(world, describe=["region"])
    assert ok and f"key {held.key}" in text
    assert not any(g.key in text or g.label in text for g in ghosts)


async def test_an_unheld_near_match_never_blocks_the_spelling_fallback_to_a_held_one(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    misspelt = _definition(f"{JIRA}/customfield_501", "Regoin", AttributeType.KEYWORD)
    ghost = _definition(f"{JIRA}/customfield_601", "Region", AttributeType.KEYWORD)
    world["provider"].rows[0] = _row(1, {misspelt.key: "EU"}, due=_day("2026-12-01"))
    world["provider"].rows.append(_row(99, {ghost.key: "x"}, due=_day("2026-12-01")))  # hidden

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        every = [*EVERY, misspelt, ghost]
        return _catalog(attr.visible(every, context.app_ids), every)

    monkeypatch.setattr(op, "load_catalog", catalog)
    ok, text = await _find(world, describe=["region"])
    assert ok and f"key {misspelt.key}" in text and ghost.key not in text


@pytest.mark.parametrize("hidden_holder", [True, False])
async def test_describe_by_name_over_hundreds_of_unheld_matches_takes_a_bounded_number_of_scans(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, hidden_holder: bool,
) -> None:
    ghosts = [_definition(f"{JIRA}/customfield_7{i:03d}", f"Region {i}", AttributeType.KEYWORD) for i in range(500)]
    if hidden_holder:
        world["provider"].rows.append(_row(99, {g.key: "x" for g in ghosts}, due=_day("2026-12-01")))  # hidden

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        every = [*EVERY, *ghosts]
        return _catalog(attr.visible(every, context.app_ids), every)

    monkeypatch.setattr(op, "load_catalog", catalog)
    before = len(world["provider"].pushed)
    ok, text = await _find(world, describe=["region"])
    assert ok and 'No attribute named like "region" on records you can open.' in text
    assert not any(g.key in text for g in ghosts)
    # Two rankings (by name, then by spelling) of 500 keys, 100 keys a scan: about ten scans, not one per key.
    assert len(world["provider"].pushed) - before <= 12


async def test_a_describe_by_name_the_deadline_stops_never_says_no_attribute_is_held(world: dict[str, Any]) -> None:
    ticks, provider = _Ticks(), world["provider"]
    scans = provider.get_record_query_candidates

    async def slow(org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        ticks.now += engine.DEADLINE_SECONDS
        return await scans(org_id, **kw)

    provider.get_record_query_candidates = slow
    with use_monotonic(ticks):
        _, text = await _find(world, describe=["Severity"], limit=0)
    assert 'No attribute named like "Severity" on records you can open.' not in text
    assert ra.NAME_NOT_FOUND_IN_SCOPE_MSG.format(name="Severity") in text
    provider.get_record_query_candidates = scans
    ok, text = await _find(world, describe=["Severity"], limit=0)
    assert ok and "Severity" in text and "No attribute named like" not in text


async def test_a_holder_older_than_a_full_scan_of_records_that_hold_the_key_empty_is_still_found(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Records whose stored text names the key with no value pass the scan's needle and hold nothing; more of them than
    one scan admits never end the check before the readable holder behind them."""
    tier = _definition(f"{JIRA}/customfield_7999", "Escalation tier", AttributeType.KEYWORD)
    world["provider"].rows += [_row(100 + i, {tier.key: None}, due=_day("2026-12-01"))
                               for i in range(ra.HELD_SCAN_CAP + 50)]
    world["provider"].rows.append(_row(900, {tier.key: "Gold"}, due=_day("2026-12-01")))

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        every = [*EVERY, tier]
        return _catalog(attr.visible(every, context.app_ids), every)

    async def admitted(_provider: object, _context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k != "r004")

    monkeypatch.setattr(op, "load_catalog", catalog)
    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    ok, text = await _find(world, describe=["escalation tier"], limit=0)
    assert ok and "Escalation tier" in text and "Gold" in text and "No attribute named like" not in text


@pytest.mark.parametrize("narrowed", [False, True], ids=["whole_scope", "narrowed"])
async def test_a_condition_on_a_key_held_behind_readable_records_that_name_it_empty_is_not_refused(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, narrowed: bool,
) -> None:
    """The visibility probe of a key a question reads: readable records newer than the holder name the key with no value,
    and each is admitted before the holder is read. The probe reads on to the holder instead of ending at the first."""
    tier = _definition(f"{JIRA}/customfield_7998", "Support tier", AttributeType.KEYWORD)
    world["provider"].rows += [_row(100 + i, {tier.key: None}, due=_day("2026-12-10")) for i in range(5)]
    world["provider"].rows.append(_row(900, {tier.key: "Gold"}, due=_day("2026-12-01")))

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        every = [*EVERY, tier]
        return _catalog(attr.visible(every, context.app_ids), every)

    async def admitted(_provider: object, _context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k != "r004")

    monkeypatch.setattr(op, "load_catalog", catalog)
    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    where: list[dict[str, Any]] = [{"field": tier.key, "missing": True}]
    if narrowed:
        where.append({"field": "due", "from": "2026-11-01"})
    ok, text = await _find(world, where=where, limit=0)
    assert ok, text
    assert text != str(attr.UnknownAttribute(tier.key)) and ra.NOT_FOUND_IN_SCOPE_MSG.split("{")[0] not in text


async def test_describe_under_a_condition_on_another_key_counts_the_matches_that_hold_it(world: dict[str, Any]) -> None:
    ok, text = await _find(world, where=[{"field": SEVERITY, "in": ["High"]}], describe=[POINTS])
    assert ok and text.splitlines()[0] == "Total: 2 matching records you can open (exact)"  # r001, r002
    assert "2 matches hold a value" in text and "from 3 to 5" in text


async def test_holders_under_a_company_condition_keep_the_requests_people_policy(world: dict[str, Any]) -> None:
    for row in world["provider"].rows[:2]:
        row["organizations"] = [{"id": "acme", "name": "Acme"}]
    where = RecordQuery.model_validate({"where": [{"organization": {"ids": ["acme"]}}]}).where
    catalog = _catalog(attr.visible(EVERY, CONTEXT.app_ids), EVERY)
    with use_clock(NOW):
        held = await ra.holders(world["state"], CONTEXT, catalog, POINTS, where=where, correlation_id="q")
    assert held.summary.holders == 2  # r001, r002


def test_two_keys_that_share_a_label_each_keep_their_value() -> None:
    other = _definition(f"{JIRA}/customfield_77", "Severity", AttributeType.KEYWORD)
    ship = DEFS[SHIP]
    binding = attr.AttributeBinding({SEVERITY: DEFS[SEVERITY], other.key: other, ship.key: ship})
    shown = op._attribute_view({SEVERITY: "High", other.key: "Sev-2", ship.key: _day("2026-12-25")}, binding)
    assert shown == {f"Severity ({SEVERITY})": "High", f"Severity ({other.key})": "Sev-2", "Ship date": "2026-12-25"}


# --- a key answers only once its connector's values pass has read it (coverage ``indexed``) --------------------------


def _current(world: dict[str, Any]) -> None:
    """Every record's values chunk read at its current version, as after a finished sync."""
    for row in world["provider"].rows:
        row["sourceVersion"], row["valuesAsOf"] = 100, encode_map({"1": 100})


async def test_a_key_whose_coverage_is_building_answers_unknown_not_missing(world: dict[str, Any]) -> None:
    _current(world)
    world["coverage"]["states"] = {SEVERITY: BUILDING, POINTS: INDEXED}
    ok, text = await _find(world, where=[{"field": SEVERITY, "missing": True}], limit=0)
    # r005 holds no severity under a current stamp: while the key is being read that says nothing.
    assert ok and "Total: 0 matching records you can open (exact)" in text.splitlines()
    assert ("records whose Severity is not known yet (the source's values for it are still being read): neither a "
            "match nor a miss.") in text
    ok, text = await _find(world, where=[{"field": POINTS, "missing": True}], limit=0)
    assert ok and text.splitlines()[0].startswith("Total: 15 ")  # an indexed key still answers absence


async def test_an_aggregate_over_a_key_still_being_read_never_says_an_unknown_record_holds_a_value(
    world: dict[str, Any],
) -> None:
    """A record unknown because its key's values pass has not finished may hold no value at all: the line about the
    records left out of the figure must be true of it too, and name no cause beyond the fixed wording."""
    _current(world)
    world["coverage"]["states"] = {SEVERITY: INDEXED, POINTS: BUILDING}
    ok, text = await _find(world, aggregate={"op": "sum", "field": POINTS}, limit=0)
    [left_out] = [line for line in text.splitlines() if line.startswith("Not in the sum: ") and "not known" in line]
    assert ok and left_out.endswith("; any value they hold is not in the sum."), left_out
    assert "holds a value" not in text and "$unreadable" not in text


async def test_a_key_with_no_coverage_document_is_unknown(world: dict[str, Any]) -> None:
    _current(world)
    world["coverage"]["states"] = {}
    ok, text = await _find(world, where=[{"field": SEVERITY, "in": ["High"]}], limit=0)
    assert ok and "Total: 0 matching records you can open (exact)" in text.splitlines()
    assert "not known yet (the source's values for it are still being read)" in text


@pytest.mark.parametrize("error", [CoverageUnreadable("coverage document is malformed"), ConnectionError("down")])
async def test_an_unreadable_coverage_document_fails_the_question_and_is_not_an_empty_answer(
    world: dict[str, Any], error: Exception, caplog: pytest.LogCaptureFixture,
) -> None:
    world["coverage"]["error"] = error
    for args in ({"where": [{"field": SEVERITY, "in": ["High"]}]}, {"describe": ["severity"]}):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert await _find(world, **args) == (False, ra.COVERAGE_UNREADABLE_MSG)
        line = logged_line(caplog.records, logging.WARNING, "record_query.coverage_unreadable")
        assert line.connector_id == JIRA and line.error_class == type(error).__name__
        assert_text_free(caplog.records, "down", "malformed")


def _stuck_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    """A coverage read that never returns, with a question deadline far longer than one read may take."""
    never = asyncio.Event()

    async def stuck(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        async def load(_connector_id: str) -> dict[str, str]:
            await never.wait()
            return {}

        return _catalog(attr.visible(EVERY, context.app_ids), EVERY, load)

    monkeypatch.setattr(op, "load_catalog", stuck)
    monkeypatch.setattr(ra, "DEADLINE_SECONDS", 1.0)
    monkeypatch.setattr(ra, "COVERAGE_READ_SECONDS", 0.05, raising=False)


@pytest.mark.parametrize("args", [{"where": [{"field": SEVERITY, "in": ["High"]}]}, {"describe": ["severity"]}])
async def test_a_coverage_read_that_outlives_its_limit_fails_the_question(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, args: dict[str, Any],
) -> None:
    _stuck_coverage(monkeypatch)
    with caplog.at_level(logging.WARNING):
        assert await asyncio.wait_for(_find(world, **args), 5) == (False, ra.COVERAGE_UNREADABLE_MSG)
    assert logged_line(caplog.records, logging.WARNING, "record_query.coverage_unreadable").error_class == "TimeoutError"


# --- a coverage outage never tells a declared key from one that does not exist ------------------------------------


def _without(monkeypatch: pytest.MonkeyPatch, missing: Any, coverage: Any) -> None:  # noqa: ANN401
    """The catalog as if ``missing`` had never been declared, its coverage read by ``coverage``."""
    every = [d for d in EVERY if d.key != missing.key]

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        return _catalog(attr.visible(every, context.app_ids), every, coverage)

    monkeypatch.setattr(op, "load_catalog", catalog)


async def _down(_connector_id: str) -> dict[str, str]:
    raise ConnectionError("down")


#: Every way the outage path is reached for a key: a condition, a group, describe by key and by name.
OUTAGE_USES: list[dict[str, Any]] = [
    {"where": [{"field": "<k>", "in": ["Tier 2"]}]},
    {"group_by": {"field": "<k>"}},
    {"describe": ["<k>"]},
    {"where": [{"field": "priority", "in": ["HIGH"]}], "describe": ["<k>"]},
    {"describe": ["escalation team"]},
]


@pytest.mark.parametrize("use", OUTAGE_USES, ids=lambda u: json.dumps(u)[:60])
async def test_a_coverage_outage_answers_a_key_no_readable_record_names_as_one_that_does_not_exist(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, use: dict[str, Any],
) -> None:
    world["provider"].rows.append(_row(97, {UNHELD.key: "Tier 2"}, due=_day("2026-12-01")))  # not readable
    world["coverage"]["error"] = ConnectionError("down")
    with caplog.at_level(logging.WARNING):
        declared = await _find(world, **_use(use, UNHELD.key))
    _without(monkeypatch, UNHELD, _down)
    assert declared == await _find(world, **_use(use, UNHELD.key))
    assert declared[1] != ra.COVERAGE_UNREADABLE_MSG
    if "escalation team" not in json.dumps(use):  # a name with no held hit binds no key: no coverage is read
        line = logged_line(caplog.records, logging.WARNING, "record_query.coverage_unreadable")
        assert line.connector_id == JIRA and line.error_class == "ConnectionError"


@pytest.mark.parametrize("use", [*OUTAGE_USES[:4], {"describe": ["severity"]}], ids=lambda u: json.dumps(u)[:60])
async def test_a_coverage_outage_still_says_could_not_be_checked_once_a_readable_record_names_the_key(
    world: dict[str, Any], caplog: pytest.LogCaptureFixture, use: dict[str, Any],
) -> None:
    world["coverage"]["error"] = ConnectionError("down")
    with caplog.at_level(logging.WARNING):
        assert await _find(world, **_use(use, SEVERITY)) == (False, ra.COVERAGE_UNREADABLE_MSG)
    line = logged_line(caplog.records, logging.WARNING, "record_query.coverage_unreadable")
    assert line.connector_id == JIRA and line.error_class == "ConnectionError"


async def test_a_coverage_outage_names_the_first_unheld_key_of_the_question(world: dict[str, Any]) -> None:
    world["coverage"]["error"] = ConnectionError("down")
    ok, text = await _find(world, where=[{"field": SEVERITY, "in": ["High"]}], describe=[UNHELD.key])
    assert (ok, text) == (False, str(attr.UnknownAttribute(UNHELD.key)))


async def test_a_coverage_read_that_never_returns_leaves_the_holder_check_its_time(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """A read that hung to the question's deadline would leave the holder check no time: every declared key would then
    answer "not found on the records that were checked" where one that does not exist answers "no such attribute"."""
    _stuck_coverage(monkeypatch)
    with caplog.at_level(logging.WARNING):
        answer = await asyncio.wait_for(_find(world, where=[{"field": UNHELD.key, "in": ["Tier 2"]}]), 5)
    assert answer == (False, str(attr.UnknownAttribute(UNHELD.key)))
    assert logged_line(caplog.records, logging.WARNING, "record_query.coverage_unreadable").error_class == "TimeoutError"


async def test_a_holder_check_reads_no_coverage(world: dict[str, Any]) -> None:
    loads: list[str] = []

    async def load(connector_id: str) -> dict[str, str]:
        loads.append(connector_id)
        raise ConnectionError("down")

    catalog = _catalog(attr.visible(EVERY, CONTEXT.app_ids), EVERY, load)
    assert (await ra.probe(world["state"], CONTEXT, catalog, SEVERITY, **_probe_args())).held
    held, finished = await ra.held_keys(world["state"], CONTEXT, catalog, [SEVERITY, UNHELD.key], **_probe_args())
    assert (held, finished) == ({SEVERITY}, True)
    assert loads == []


async def test_a_connector_with_more_fields_than_one_chunk_reads_no_chunk_from_its_place(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    fields = [_definition(f"{JIRA}/customfield_{20000 + i}", f"Field {i}", AttributeType.KEYWORD) for i in range(501)]
    first, last = fields[0], fields[-1]
    states = {first.key: BUILDING, last.key: INDEXED}

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        async def load(_connector_id: str) -> dict[str, str]:
            return dict(states)

        return _catalog(attr.visible(fields, context.app_ids), fields, load)

    monkeypatch.setattr(op, "load_catalog", catalog)
    world["provider"].rows = [_row(1, {first.key: "a", last.key: "z"}), _row(2, {POINTS: 1})]
    _current(world)
    # The key last in catalog order was read with the chunk-1 stamp: it answers, value and absence alike.
    ok, text = await _find(world, where=[{"field": last.key, "missing": True}], limit=0)
    assert ok and text.splitlines()[0] == "Total: 1 matching records you can open (exact)"
    ok, text = await _find(world, where=[{"field": last.key, "in": ["z"]}], limit=0)
    assert ok and text.splitlines()[0] == "Total: 1 matching records you can open (exact)"
    # The key first in catalog order is still being read: unknown on every record, never a value or a miss.
    ok, text = await _find(world, where=[{"field": first.key, "missing": True}], limit=0)
    assert ok and "Total: 0 matching records you can open (exact)" in text.splitlines()
    assert "Not counted: 2 records whose Field 0" in text


async def test_coverage_is_read_only_for_the_connectors_of_the_keys_the_query_names(world: dict[str, Any]) -> None:
    await _find(world, where=[{"field": "priority", "in": ["HIGH"]}])
    assert world["coverage"]["loads"] == []
    ok, _ = await _find(world, where=[{"field": POINTS, "from": 100}], describe=[SEVERITY])
    # One read for the question, its holder probes and describe included.
    assert ok and world["coverage"]["loads"] == [JIRA]


async def test_a_key_that_is_not_indexed_pushes_no_prune(world: dict[str, Any]) -> None:
    _current(world)
    world["coverage"]["states"] = {POINTS: INDEXED}
    provider: FakeProvider = world["provider"]
    await _find(world, where=[{"field": SEVERITY, "in": ["High"]}, {"field": POINTS, "from": 1}], limit=0)
    pushed = provider.pushed[0]
    assert [a["needle"] for a in pushed["attributes"]] == [f'"{POINTS}":']
    provider.pushed.clear()
    await _find(world, where=[{"any_of": [{"field": SEVERITY, "in": ["High"]}, {"field": POINTS, "from": 1}]}],
                limit=0)
    assert "any_attributes" not in provider.pushed[0]


# --- the process's cached catalog finds candidates; the store decides ------------------------------------------------


class _CountingConfig(InMemoryConfigService):
    """Counts the catalog's reads; ``pointer_error`` fails every read of a scope's pointer."""

    def __init__(self) -> None:
        super().__init__()
        self.catalog_reads: list[str] = []
        self.pointer_error: Exception | None = None

    async def get_config(self, key: str, default: Any = None, use_cache: bool = True, **kw: Any) -> Any:  # noqa: ANN401
        if key.startswith(catalog_store_module.V2_ROOT):
            self.catalog_reads.append(key)
            if self.pointer_error is not None and key.endswith("/pointer"):
                raise self.pointer_error
        return await super().get_config(key, default, use_cache, **kw)


def _pointer(scope: str) -> str:
    return f"{catalog_store_module.V2_ROOT}/{CONTEXT.org_id}/{scope}/pointer"


@pytest.fixture
async def stored(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """``world`` with its catalog read from a v2 catalog store through the process's cache, as ``load_catalog`` does,
    and every key of the Jira connector ``indexed``."""
    config = _CountingConfig()
    monkeypatch.setattr(lookup_module, "_caches", {})
    monkeypatch.setattr(op, "load_catalog", ra.load_catalog)
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    jira = [d for d in EVERY if d.connector_id == JIRA]
    await store.save_scope(CONTEXT.org_id, JIRA, jira)
    await CoverageStore(config).update(  # type: ignore[arg-type]
        CONTEXT.org_id, JIRA, lambda _: {d.key: INDEXED for d in jira})
    world["state"]["config_service"] = config
    world["config"] = config
    world["store"] = store
    world["jira"] = jira
    return world


async def _close(stored: dict[str, Any], key: str) -> None:
    """An admin restricts ``key``: another process saves the scope."""
    jira = [dataclasses.replace(d, visibility=Visibility.RESTRICTED) if d.key == key else d for d in stored["jira"]]
    await stored["store"].save_scope(CONTEXT.org_id, JIRA, jira)


async def _cold(stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch, **kw: Any) -> tuple[bool, str]:  # noqa: ANN401
    """The answer of a process that has cached nothing."""
    monkeypatch.setattr(lookup_module, "_caches", {})
    return await _find(stored, **kw)


#: A filter, a group, describe by key and describe by name.
CLOSED_USES: list[dict[str, Any]] = [
    {"where": [{"field": SEVERITY, "in": ["High"]}]},
    {"group_by": {"field": SEVERITY}},
    {"describe": [SEVERITY]},
    {"describe": ["severity"]},
]


@pytest.mark.parametrize("use", CLOSED_USES, ids=lambda u: json.dumps(u)[:60])
async def test_a_field_closed_after_the_catalog_was_cached_answers_as_one_that_does_not_exist(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch, use: dict[str, Any],
) -> None:
    ok, warm = await _find(stored, **use)
    assert ok and "Severity" in warm and "High" in warm  # the catalog is cached, the field open
    await _close(stored, SEVERITY)
    closed = await _find(stored, **use)  # the same process, well inside the cache's lifetime, no clock moved
    assert "Severity (" not in closed[1] and "High (" not in closed[1]
    assert closed == await _cold(stored, monkeypatch, **use)


async def test_a_definition_that_differs_from_the_cached_one_drops_the_orgs_cached_catalog(
    stored: dict[str, Any],
) -> None:
    await _find(stored, where=[{"field": SEVERITY, "in": ["High"]}])
    cache = lookup_module.catalog_cache(stored["config"])
    assert cache._fresh(CONTEXT.org_id) is not None
    await _close(stored, SEVERITY)
    await _find(stored, where=[{"field": POINTS, "from": 1}])  # a key of the same scope
    assert cache._fresh(CONTEXT.org_id) is None


async def test_a_confirm_costs_one_pointer_read_per_bound_scope_and_no_page_read_while_the_generation_stands(
    stored: dict[str, Any],
) -> None:
    await _find(stored, where=[{"field": SEVERITY, "in": ["High"]}])
    config: _CountingConfig = stored["config"]
    config.catalog_reads.clear()
    ok, _ = await _find(stored, where=[{"field": SEVERITY, "in": ["High"]}, {"field": POINTS, "from": 1}],
                        group_by={"field": TEAMS}, describe=[POINTS, "story points"])
    assert ok, _
    assert config.catalog_reads == [_pointer(JIRA)]
    cache = lookup_module.catalog_cache(config)
    assert cache._fresh(CONTEXT.org_id) is not None  # an unchanged scope keeps the process's catalog


async def test_a_question_that_names_no_attribute_reads_no_pointer(stored: dict[str, Any]) -> None:
    await _find(stored, where=[{"field": SEVERITY, "in": ["High"]}])
    config: _CountingConfig = stored["config"]
    config.catalog_reads.clear()
    ok, _ = await _find(stored, where=[{"field": "priority", "in": ["HIGH"]}], describe=["no such field anywhere"])
    assert ok and config.catalog_reads == []


async def test_a_pointer_that_cannot_be_read_never_serves_the_cached_definition(
    stored: dict[str, Any], caplog: pytest.LogCaptureFixture,
) -> None:
    await _find(stored, where=[{"field": SEVERITY, "in": ["High"]}])
    stored["config"].pointer_error = ConnectionError("down")
    stored["provider"].rows.append(_row(97, {UNHELD.key: "Tier 2"}, due=_day("2026-12-01")))  # not readable
    unheld = [_use(json.loads(json.dumps(u).replace(SEVERITY, "<k>")), UNHELD.key) for u in CLOSED_USES[:3]]
    for use, expected in [*((u, ra.CATALOG_UNREADABLE_MSG) for u in CLOSED_USES),
                          # The holder check first: a key no readable record names answers as one that does not exist.
                          *((u, str(attr.UnknownAttribute(UNHELD.key))) for u in unheld)]:
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert await _find(stored, **use) == (False, expected), use
        assert logged_line(caplog.records, logging.WARNING, "record_query.catalog_unconfirmed").error_class == (
            "ConnectionError")
        assert_text_free(caplog.records, "down")


async def _roll_back(stored: dict[str, Any], scope: str) -> None:
    """The oldest v1-only build saves ``scope`` after v2 sealed it: that scope reads as rolled back."""
    if scope != JIRA:
        await stored["store"].save_scope(
            CONTEXT.org_id, scope, [_definition(f"{scope}/c1", "Codename", AttributeType.KEYWORD)])
    await v1_build(stored["config"]).save_scope(CONTEXT.org_id, scope, [frozen.AttributeDefinition(
        key=f"{scope}/c9", label="Old", type=frozen.AttributeType.KEYWORD, connector_name="JIRA", connector_id=scope)])


@pytest.mark.parametrize("scope", [ANY_SOURCE, ORG_SCOPE])
async def test_a_scope_that_cannot_be_read_stops_only_the_keys_and_names_that_may_be_its(
    stored: dict[str, Any], scope: str,
) -> None:
    await _roll_back(stored, scope)
    ok, text = await _find(stored, where=[{"field": SEVERITY, "in": ["High"]}])
    assert ok and "could not be read" not in text, "a key of a scope that was read answers as usual"
    for key in (f"{scope}/c1", f"{scope}/never_existed"):
        assert await _find(stored, where=[{"field": key, "in": ["x"]}]) == (False, ra.CATALOG_UNREADABLE_MSG)
    ok, text = await _find(stored, describe=["severity", "codename"])
    assert ok and "Severity (" in text
    assert "could not be read; a name not found here may still be one of them." in text
    assert 'No attribute named like "codename" in the sources that could be read.' in text


async def test_the_askers_own_source_that_cannot_be_read_is_never_answered_as_no_such_attribute(
    stored: dict[str, Any],
) -> None:
    await _roll_back(stored, JIRA)
    assert await _find(stored, where=[{"field": SEVERITY, "in": ["High"]}]) == (False, ra.CATALOG_UNREADABLE_MSG)
    ok, text = await _find(stored, describe=["severity"])
    assert ok and "could not be read; a name not found here may still be one of them." in text
    assert "on records you can open." not in text


async def test_an_unreadable_source_the_asker_cannot_open_is_not_told(stored: dict[str, Any]) -> None:
    await _roll_back(stored, "hidden")
    ok, text = await _find(stored, describe=["codename"])
    assert ok and "could not be read" not in text
    assert 'No attribute named like "codename" on records you can open.' in text
    assert await _find(stored, where=[{"field": "hidden/c1", "in": ["x"]}]) == (
        False, str(attr.UnknownAttribute("hidden/c1")))


# --- a value the source holds that could not be read whole ----------------------------------------------------------

def _unreadable_points(world: dict[str, Any]) -> None:
    """r005 holds story points the source could not give whole; r004 is not readable, r002 holds 5, r003 holds 8."""
    world["provider"].rows[4]["sourceAttributes"] = encode_map({POINTS: unreadable(Unreadable.READ_FAILED)})


@pytest.mark.parametrize("op_name", ["sum", "avg", "min", "max"])
async def test_an_aggregate_over_an_unreadable_value_is_not_exact_and_never_says_the_record_lacks_it(
    world: dict[str, Any], op_name: str,
) -> None:
    _unreadable_points(world)
    ok, text = await _find(world, aggregate={"op": op_name, "field": POINTS}, limit=0)
    lines = text.splitlines()
    [figure] = [line for line in lines if line.startswith(f"{op_name} of Story points: ")]
    assert ok and figure.endswith("(not exact)"), figure
    assert (f"Not in the {op_name}: 1 matching records whose Story points is not known ({op.UNKNOWN_ATTRIBUTE_VALUE}); "
            f"any value they hold is not in the {op_name}.") in lines
    # The fourteen others hold none: those alone "do not carry" it.
    assert f"Not in the {op_name}: 14 matching records do not carry Story points." in lines


async def test_a_group_whose_aggregate_leaves_out_an_unreadable_value_is_not_exact(world: dict[str, Any]) -> None:
    _unreadable_points(world)
    world["provider"].rows[4]["sourceAttributes"] = encode_map(
        {POINTS: unreadable(Unreadable.OVER_CAP), SEVERITY: "High"})
    ok, text = await _find(world, aggregate={"op": "sum", "field": POINTS}, group_by={"field": SEVERITY}, limit=0)
    [high] = [line for line in text.splitlines() if line.startswith("- High: ")]
    assert ok and high == "- High: 3, sum 8, 1 with Story points not known (not exact)", high
    [low] = [line for line in text.splitlines() if line.startswith("- Low: ")]
    assert low == "- Low: 1, sum 8 (exact)", low


async def test_records_whose_value_is_not_known_are_told_from_those_outside_the_key_by_their_own_types(world: dict[str, Any]) -> None:
    """Grouped by the key: each line without a group counts, types and values its own records. A Jira file holds no
    Jira field, whatever its stored claims say: it is outside the key, summed and lacking nothing, never ``(no <key>)``."""
    rows = world["provider"].rows
    rows[4]["recordType"] = rows[6]["recordType"] = "FILE"
    rows[4]["sourceAttributes"] = encode_map({SEVERITY: unreadable(Unreadable.READ_FAILED), POINTS: 13})
    rows[5]["sourceAttributes"] = encode_map({SEVERITY: unreadable(Unreadable.CUT), POINTS: unreadable(Unreadable.CUT)})
    rows[6]["sourceAttributes"] = encode_map({POINTS: 2})
    ok, text = await _find(world, group_by={"field": SEVERITY}, limit=0)
    lines = text.splitlines()
    assert ok and f"- ({SEVERITY} does not apply): 2 (exact): 2 FILE" in lines, text
    assert f"- unknown ({SEVERITY} not read): 1 (exact): 1 TICKET" in lines
    assert not any(line.startswith(f"- (no {SEVERITY})") for line in lines)
    ok, text = await _find(world, aggregate={"op": "sum", "field": POINTS}, group_by={"field": SEVERITY}, limit=0)
    lines = text.splitlines()
    assert ok and f"- ({SEVERITY} does not apply): 2 (exact): 2 FILE" in lines, text
    assert f"- unknown ({SEVERITY} not read): 1, 1 with Story points not known (not exact): 1 TICKET" in lines


async def test_an_unknown_value_of_a_key_that_answers_never_names_one_cause_or_promises_a_later_answer(
    world: dict[str, Any],
) -> None:
    _unreadable_points(world)
    ok, text = await _find(world, where=[{"field": POINTS, "from": 1}], limit=0)
    line = f"Not counted: 1 records whose Story points is not known ({op.UNKNOWN_ATTRIBUTE_VALUE}): neither a match nor a miss."
    assert ok and line in text.splitlines(), text
    assert "not known yet" not in text and "read_failed" not in text and "$unreadable" not in text


async def test_a_pruned_key_condition_says_records_outside_the_key_are_not_counted(world: dict[str, Any]) -> None:
    """A value condition lets the store skip every record whose stored claims lack the key, so the Jira files it does not
    apply to are never read: the answer says they are not counted rather than giving a short count or none. ``missing:
    true`` prunes nothing, and counts them."""
    rows = world["provider"].rows
    rows[4]["recordType"] = rows[6]["recordType"] = "FILE"
    ok, text = await _find(world, where=[{"field": SEVERITY, "in": ["High"]}], limit=0)
    assert ok and "Not counted: records an attribute does not apply to (their type, or where they are filed), for " \
                  "Severity; only records whose stored values name it were read." in text, text
    assert "does not apply to the record" not in text
    ok, text = await _find(world, where=[{"field": SEVERITY, "missing": True}], limit=0)
    assert ok and "Not matched, because the attribute does not apply to the record (its type, or where it is filed): " \
                  "2 records for Severity." in text, text
    assert "Not counted: records an attribute does not apply to" not in text


async def test_after_one_keys_prune_no_other_keys_not_applicable_count_is_given_as_whole(world: dict[str, Any]) -> None:
    """``Severity in High`` prunes records without Severity; the Jira files Story points does not apply to go with them,
    so a Story points count beside it would be short: both keys are said to be not counted."""
    rows = world["provider"].rows
    rows[4]["recordType"] = rows[6]["recordType"] = "FILE"
    ok, text = await _find(world, where=[{"field": SEVERITY, "in": ["High"]}, {"field": POINTS, "missing": True}],
                           limit=0)
    assert ok and "Not counted: records an attribute does not apply to (their type, or where they are filed), for " \
                  "Story points, Severity; only records whose stored values name it were read." in text, text
    assert "does not apply to the record" not in text
