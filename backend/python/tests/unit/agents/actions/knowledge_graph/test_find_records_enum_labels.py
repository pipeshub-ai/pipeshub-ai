"""``find_records`` shows an enum attribute's options by label wherever an answer shows a value: a row's attributes,
the groups (facets) of a grouping, ``describe``'s values, the values a condition that matched nothing could have
matched. The stored value is the option id (a label group's child id, a dropdown's option id), which names nothing
the asker can read, so it is never shown: an option the definition does not list shows as unknown (removed, for a
deprecated definition) and is still counted. Values shown alike count a record once. The conditions as applied stay in
the asker's own words, and a restricted enum's option names never show anywhere."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import record_attributes as ra
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.config.constants.arangodb import Connectors
from app.models import entities
from app.modules.attributes.coverage import INDEXED
from app.modules.attributes.definition import (
    AttributeType,
    Cardinality,
    DefinitionStatus,
    Visibility,
)
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.judge import JudgeOutcome
from app.modules.retrieval.record_query.model import RecordQuery, RecordQueryResult
from app.utils.clock import use_clock
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state
from tests.unit.modules.retrieval.test_record_query_attributes import (
    CONTEXT,
    DEFS,
    JIRA,
    NOW,
    SEVERITY,
    FakeProvider,
    _day,
    _definition,
    _row,
)


@pytest.fixture(autouse=True)
def _jira_writes_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """These questions ask about a Jira connector whose values are written: its keys answer only while it is listed."""
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))


BUG, FEATURE, CHORE = "6f1c2a90-0b7e-4d0e-9c55-3e1f7a2b9d01", "9a2e4b11-5c3d-4f6a-8b7c-1d2e3f4a5b6c", "c3d4e5f6-0718-4293-a4b5-c6d7e8f9a0b1"
#: Options the source removed after records took them: the definition no longer lists them.
GONE, GONE2 = "0d0e0f10-1112-4314-9516-171819202122", "1e1f2021-2223-4425-a627-28292a2b2c2d"
TYPE = _definition(f"{JIRA}/labelgroup_type", "Type", AttributeType.ENUM,
                   enum_values=((BUG, "Bug"), (FEATURE, "Feature"), (CHORE, "Chore")))
AREAS = _definition(f"{JIRA}/labelgroup_area", "Area", AttributeType.ENUM, cardinality=Cardinality.MANY,
                    enum_values=(("a1", "Web"), ("a2", "Data"), ("a3", "Web")))
#: Restricted per user at the source: invisible to everyone, its option names included.
TIER = _definition(f"{JIRA}/customfield_tier", "Contract tier", AttributeType.ENUM, visibility=Visibility.RESTRICTED,
                   enum_values=((BUG, "Platinum"), ("p2", "Diamond")))
EVERY = [*DEFS.values(), TYPE, AREAS, TIER]
STORED_IDS = (BUG, FEATURE, CHORE, GONE, GONE2, "a1", "a2", "a3", "p2")
HIDDEN_NAMES = ("Contract tier", "Platinum", "Diamond", TIER.key)


def _world() -> list[dict[str, Any]]:
    return [
        _row(1, {TYPE.key: BUG, AREAS.key: ["a1", "a2"], SEVERITY: "High", TIER.key: BUG}, due=_day("2026-12-01")),
        # a1 and a3 share the label "Web"; GONE and GONE2 are both unlisted: each shown once, counted once.
        _row(2, {TYPE.key: BUG, AREAS.key: ["a1", "a3", GONE, GONE2], TIER.key: "p2"}, due=_day("2026-12-02")),
        _row(3, {TYPE.key: FEATURE, TIER.key: BUG}, due=_day("2026-12-03")),
        _row(4, {TYPE.key: GONE}, due=_day("2026-12-04")),
        _row(5, {SEVERITY: "Low"}, due=_day("2026-12-05")),
    ]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    provider = FakeProvider(_world())
    every = list(EVERY)

    async def admitted(_provider: object, _context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(keys)

    async def load(connector_id: str) -> dict[str, str]:
        return {d.key: INDEXED for d in every if d.connector_id == connector_id}

    async def catalog(_state: object, context: Any) -> ra.Catalog:  # noqa: ANN401
        return ra.Catalog(attr.visible(every, context.app_ids), every, load)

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
    return {"state": state, "provider": provider, "every": every}


async def _find(world: dict[str, Any], **kw: Any) -> str:  # noqa: ANN401
    with use_clock(NOW):
        ok, text = await op.execute_find_records(world["state"], **kw)
    assert ok, text
    return text


def _rows(text: str) -> list[dict[str, Any]]:
    return [json.loads(ln[2:]) for ln in text.splitlines() if ln.startswith("- {")]


def _no_stored_id(text: str) -> None:
    for option in STORED_IDS:
        assert f'"{option}"' not in text and f"{option} (" not in text and f"- {option}:" not in text, (option, text)
    for name in HIDDEN_NAMES:
        assert name not in text, (name, text)


async def test_a_row_shows_each_option_by_its_label_and_an_unlisted_one_as_unknown(world: dict[str, Any]) -> None:
    text = await _find(world, where=[{"field": TYPE.key, "missing": False}, {"field": AREAS.key, "missing": False}],
                       limit=5)
    rows = {r["title"]: r["attributes"] for r in _rows(text)}
    assert rows["Issue 1"]["Type"] == "Bug" and rows["Issue 1"]["Area"] == ["Web", "Data"]
    assert rows["Issue 2"]["Type"] == "Bug" and sorted(rows["Issue 2"]["Area"]) == sorted(["Web", attr.UNKNOWN_OPTION])
    _no_stored_id(text)


async def test_a_grouping_by_an_enum_shows_each_group_by_its_label_with_exact_counts(world: dict[str, Any]) -> None:
    text = await _find(world, where=[{"field": TYPE.key, "missing": False}], group_by={"field": TYPE.key}, limit=0)
    assert "- Bug: 2 (exact)" in text and "- Feature: 1 (exact)" in text
    # An option the definition no longer lists keeps its record in the count, under a name, never its id.
    assert f"- {attr.UNKNOWN_OPTION}: 1 (exact)" in text
    _no_stored_id(text)


async def test_a_multi_select_facet_counts_a_record_once_under_each_name_it_shows(world: dict[str, Any]) -> None:
    text = await _find(world, where=[{"field": AREAS.key, "missing": False}], group_by={"field": AREAS.key}, limit=0)
    # Issue 2 holds a1 and a3 (both "Web") and two unlisted options: one count each.
    assert "- Web: 2 (exact)" in text and "- Data: 1 (exact)" in text
    assert f"- {attr.UNKNOWN_OPTION}: 1 (exact)" in text
    _no_stored_id(text)


async def test_describe_counts_each_option_under_its_label(world: dict[str, Any]) -> None:
    text = await _find(world, describe=[TYPE.key, AREAS.key], limit=0)
    line = next(ln for ln in text.splitlines() if ln.startswith("Type (enum"))
    assert "4 records you can open hold a value" in line
    assert "values: Bug (2), " in line and "Feature (1)" in line and f"{attr.UNKNOWN_OPTION} (1)" in line
    areas = next(ln for ln in text.splitlines() if ln.startswith("Area (enum"))
    assert "values: Web (2), " in areas and "Data (1)" in areas and f"{attr.UNKNOWN_OPTION} (1)" in areas
    _no_stored_id(text)


async def test_describe_by_name_shows_option_labels(world: dict[str, Any]) -> None:
    text = await _find(world, describe=["type"], limit=0)
    line = next(ln for ln in text.splitlines() if ln.startswith("- Type (enum"))
    assert "Bug (2)" in line and "Feature (1)" in line
    _no_stored_id(text)


async def test_a_condition_that_matched_nothing_lists_the_options_on_readable_records_by_label(
    world: dict[str, Any],
) -> None:
    text = await _find(world, where=[{"field": TYPE.key, "in": ["Chore"]}])
    assert "Total: 0 " in text
    line = next(ln for ln in text.splitlines() if ln.startswith("Values of Type"))
    assert line.startswith(f"Values of Type on records you can open ({ra.OPTIONS_MATCH}): Bug (2), ")
    assert "Feature (1)" in line and f"{attr.UNKNOWN_OPTION} (1)" in line
    # Only values readable records hold: Chore is an option no record holds, so it is never suggested.
    assert "Chore (" not in line and "case included" not in line
    _no_stored_id(text)


async def test_a_keyword_miss_hint_keeps_its_wording(world: dict[str, Any]) -> None:
    text = await _find(world, where=[{"field": SEVERITY, "in": ["high"]}])
    assert f"Values of Severity on records you can open ({ra.VALUES_MATCH}): High (1)" in text


def _applied_line(text: str) -> str:
    return next(ln for ln in text.splitlines() if ln.startswith("Conditions as applied: "))


async def test_the_conditions_as_applied_keep_the_words_they_were_asked_in(world: dict[str, Any]) -> None:
    text = await _find(world, where=[{"any_of": [{"field": TYPE.key, "in": ["bug"]},
                                                 {"field": TYPE.key, "in": ["Feature", "Nope"]}]}], limit=0)
    assert '"in":["bug"]' in _applied_line(text) and '"in":["Feature","Nope"]' in _applied_line(text)
    _no_stored_id(text)


async def test_a_guessed_option_id_is_never_answered_with_its_name(world: dict[str, Any]) -> None:
    """No readable record holds Chore, so nothing may say that the id names it."""
    text = await _find(world, where=[{"field": TYPE.key, "in": [CHORE]}], limit=0)
    assert "Total: 0 " in text and "Chore" not in text
    assert f'"in":["{CHORE}"]' in _applied_line(text)


async def test_one_of_two_options_sharing_a_label_is_not_shown_as_both(world: dict[str, Any]) -> None:
    by_id = await _find(world, where=[{"field": AREAS.key, "in": ["a3"]}], limit=0)
    by_label = await _find(world, where=[{"field": AREAS.key, "in": ["Web"]}], limit=0)
    assert "Total: 1 " in by_id and '"in":["a3"]' in _applied_line(by_id)
    assert "Total: 2 " in by_label and '"in":["Web"]' in _applied_line(by_label)


@pytest.mark.parametrize(("asked", "total"), [("Bug", 2), ("bug", 2), ("Web", 2), ("Data", 1)])
async def test_a_label_copied_from_the_answer_matches_its_records(world: dict[str, Any], asked: str, total: int) -> None:
    key = TYPE.key if asked.lower() == "bug" else AREAS.key
    text = await _find(world, where=[{"field": key, "in": [asked]}], limit=0)
    assert text.splitlines()[0] == f"Total: {total} matching records you can open (exact)"


async def test_a_deprecated_definition_shows_an_unlisted_option_as_removed(world: dict[str, Any]) -> None:
    world["every"][world["every"].index(TYPE)] = dataclasses.replace(TYPE, status=DefinitionStatus.DEPRECATED)
    text = await _find(world, where=[{"field": TYPE.key, "missing": False}], group_by={"field": TYPE.key}, limit=5)
    assert f"- {attr.REMOVED_OPTION}: 1 (exact)" in text
    assert {r["title"]: r["attributes"]["Type"] for r in _rows(text)}["Issue 4"] == attr.REMOVED_OPTION
    _no_stored_id(text)


async def test_a_restricted_enum_names_no_option_on_any_path(world: dict[str, Any]) -> None:
    """A hidden twin: the restricted key holds the same stored ids as a visible one on the same records."""
    for kw in (
        {"where": [{"field": TYPE.key, "missing": False}], "limit": 5},
        {"where": [{"field": TYPE.key, "missing": False}], "group_by": {"field": TYPE.key}, "limit": 0},
        {"describe": [TYPE.key, AREAS.key], "limit": 0},
        {"describe": ["contract tier"], "limit": 0},
        {"describe": ["platinum"], "limit": 0},
        {"where": [{"field": TYPE.key, "in": ["Chore"]}]},
    ):
        _no_stored_id(await _find(world, **kw))
    for kw in ({"where": [{"field": TIER.key, "in": ["Platinum"]}]}, {"describe": [TIER.key]},
               {"group_by": {"field": TIER.key}}):
        with use_clock(NOW):
            ok, text = await op.execute_find_records(world["state"], **kw)
        assert not ok and text == str(attr.UnknownAttribute(TIER.key))
        assert "Platinum" not in text and "Diamond" not in text and "Contract tier" not in text


def test_the_resolver_reads_only_the_definition_and_never_shows_a_stored_id() -> None:
    assert attr.shown_value(TYPE, BUG) == "Bug"
    assert attr.shown_value(TYPE, GONE) == attr.UNKNOWN_OPTION
    assert attr.shown_value(AREAS, ["a1", "a3", "a2", GONE, GONE2]) == ["Web", "Data", attr.UNKNOWN_OPTION]
    assert attr.shown_value(DEFS[SEVERITY], "High") == "High"
    assert attr.options_of(AREAS, "web") == ["a1", "a3"] and attr.options_of(TYPE, BUG) == [BUG]
    assert attr.options_of(TYPE, "Nope") == ["Nope"]


def test_only_a_bound_key_is_shown_and_a_non_enum_value_is_left_as_stored() -> None:
    binding = attr.AttributeBinding({TYPE.key: TYPE, SEVERITY: DEFS[SEVERITY]})
    shown = op._attribute_view({TYPE.key: BUG, SEVERITY: "High", TIER.key: "p2"}, binding)
    assert shown == {"Type": "Bug", "Severity": "High"}


def test_rows_ranked_by_the_text_step_show_options_by_label() -> None:
    query = RecordQuery.model_validate({"where": [{"field": TYPE.key, "missing": False}], "text": {"about": "login"}})
    result = RecordQueryResult(total=1, text_step="ran", ranked_within="filter",
                               ranked=[{"title": "Issue 1", "record_id": "r001", "attributes": {TYPE.key: BUG}}])
    text = op.render(query, result, attributes=attr.AttributeBinding({TYPE.key: TYPE}))
    ranked = [r for r in _rows(text) if r.get("record_id") == "r001"]
    assert ranked and ranked[0]["attributes"] == {"Type": "Bug"}
    _no_stored_id(text)


async def _judged(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, asked: dict[str, Any], *held: dict[str, Any],
) -> tuple[str, list[dict[str, Any]], str]:
    """The conditions and the rows the judge reads, and the answer. Search finds records that hold ``held`` and no
    priority: only their text can say that one, so the recall check decides on the attributes and leaves it open."""
    seen: dict[str, Any] = {"conditions": "", "known": []}
    rows = [{**_row(20 + i, {TIER.key: BUG, **values}), "ticket": None} for i, values in enumerate(held)]
    world["provider"].rows += rows

    async def judge(model: Any, conditions: str, candidates: list[Any], **kw: Any) -> Any:  # noqa: ANN401
        seen.update(conditions=conditions, known=[c.known for c in candidates])
        return JudgeOutcome(ran=False, error="no_model")

    async def hits() -> list[str]:
        return [r["_key"] for r in rows]

    monkeypatch.setattr(op, "start_search", lambda *_, **__: asyncio.ensure_future(hits()))
    monkeypatch.setattr(op.judge_module, "judge", judge)
    text = await _find(world, where=[asked, {"field": "priority", "in": ["HIGHEST"]}], limit=0)
    return seen["conditions"], seen["known"], text


async def test_the_judge_reads_the_options_of_a_stored_row_by_label(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    conditions, known, text = await _judged(
        world, monkeypatch, {"all_of": [{"field": TYPE.key, "in": ["Bug"]}, {"field": AREAS.key, "missing": False}]},
        {TYPE.key: BUG, AREAS.key: ["a1", GONE]})
    assert '"in":["Bug"]' in conditions
    assert [k["attributes"] for k in known] == [{"Type": "Bug", "Area": [attr.UNKNOWN_OPTION, "Web"]}]
    assert '"Type":"Bug"' in text
    _no_stored_id(conditions + json.dumps(known) + text)


async def test_the_judge_is_told_the_name_of_an_asked_id_only_if_its_rows_hold_the_option(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    conditions, _, text = await _judged(world, monkeypatch, {"field": TYPE.key, "in": [BUG, CHORE]}, {TYPE.key: BUG})
    assert f'"in":["Bug","{CHORE}"]' in conditions and "Chore" not in conditions + text


@pytest.mark.parametrize(("asked", "kept"), [
    ({"field": TYPE.key, "in": ["Bug"]}, ["Bug"]),
    ({"not": {"field": TYPE.key, "in": ["Bug"]}}, ["Feature", None]),
])
async def test_the_recall_check_decides_an_option_condition_on_what_the_record_holds(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, asked: dict[str, Any], kept: list[str | None],
) -> None:
    _, known, _ = await _judged(world, monkeypatch, asked, {TYPE.key: BUG}, {TYPE.key: FEATURE}, {})
    assert sorted(str((k.get("attributes") or {}).get("Type")) for k in known) == sorted(map(str, kept))


async def test_an_option_whose_label_another_shares_stays_an_id_for_the_judge(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """a1 and a3 are both "Web": by label, a record of a1 would read as the one the condition leaves out."""
    conditions, known, _ = await _judged(
        world, monkeypatch, {"not": {"field": AREAS.key, "in": ["a3"]}}, {AREAS.key: ["a1"]}, {AREAS.key: ["a3"]})
    assert '"in":["a3"]' in conditions and [k["attributes"] for k in known] == [{"Area": ["Web"]}]


def test_the_judge_reads_both_meanings_of_a_word_that_is_an_id_and_a_label() -> None:
    assert attr.judged_words(PADDED, ["bug"], {"bug"}) == ["Defect", "bug"]
    assert attr.judged_words(PADDED, ["bug"], ()) == ["bug"]


async def test_each_condition_keeps_its_own_words_though_both_name_one_option(world: dict[str, Any]) -> None:
    text = await _find(world, where=[{"any_of": [{"field": TYPE.key, "in": [BUG]}, {"not": {"field": TYPE.key, "in": ["bug"]}}]},
                                     {"field": TYPE.key, "in": ["BUG"]}], limit=0)
    line = _applied_line(text)
    assert line.index(f'["{BUG}"]') < line.index('["bug"]') < line.index('["BUG"]')


#: A source that lists its options with outer spaces and in decomposed Unicode; the resolver stores each in NFC, trimmed.
PADDED = _definition(f"{JIRA}/labelgroup_kind", "Kind", AttributeType.ENUM,
                     enum_values=((" Bug ", " Bug "), ("Cafe\u0301", "Cafe\u0301"), ("opt-2", "Bug"), ("bug", "Defect")))


def test_a_stored_value_finds_its_option_however_the_source_spelled_the_id() -> None:
    assert attr.shown_value(PADDED, "Bug") == " Bug "
    assert attr.shown_value(PADDED, "Caf\u00e9") == "Cafe\u0301"
    assert attr.shown_value(PADDED, "Nope") == attr.UNKNOWN_OPTION


@pytest.mark.parametrize(("asked", "options"), [
    ("Caf\u00e9", ["Caf\u00e9"]),
    (" cafe\u0301 ", ["Caf\u00e9"]),
    # An id and the label of another option: both, so a label copied from an answer never loses an option.
    ("bug", ["Bug", "opt-2", "bug"]),
    ("Defect", ["bug"]),
    ("Nope", ["Nope"]),
])
def test_a_condition_value_names_every_option_whose_id_or_label_it_is_compared_canonically(
    asked: str, options: list[str],
) -> None:
    assert sorted(attr.options_of(PADDED, asked)) == sorted(options)


#: Two options whose labels differ only in case: shown, grouped and counted as two values.
CASED = _definition(f"{JIRA}/labelgroup_cased", "Cased", AttributeType.ENUM, enum_values=(("c1", "Web"), ("c2", "web")))


@pytest.mark.parametrize(("asked", "options"), [("Web", ["c1"]), ("web", ["c2"]), ("WEB", ["c1", "c2"])])
def test_a_label_shown_as_its_own_value_selects_only_its_option(asked: str, options: list[str]) -> None:
    assert attr.shown_value(CASED, ["c1", "c2"]) == ["Web", "web"]
    assert attr.options_of(CASED, asked) == options


async def test_the_retry_hint_says_an_unknown_option_cannot_be_asked_for(world: dict[str, Any]) -> None:
    text = await _find(world, where=[{"field": TYPE.key, "in": ["Chore"]}])
    line = next(ln for ln in text.splitlines() if ln.startswith("Values of Type"))
    assert "an unknown or removed option cannot be asked for" in line and f"{attr.UNKNOWN_OPTION} (1)" in line


def test_labels_that_differ_only_in_outer_spaces_are_counted_as_the_rows_show_them() -> None:
    d = _definition(f"{JIRA}/labelgroup_spaced", "Spaced", AttributeType.ENUM, cardinality=Cardinality.MANY,
                    enum_values=(("a1", " Web "), ("a2", "Web")))
    rows = [{attr.VALUES: {d.key: ["a1", "a2"]}}, {attr.VALUES: {d.key: "a2"}}]
    assert attr.summarize(d.key, rows, definition=d).values == [("Web", 2), (" Web ", 1)]
