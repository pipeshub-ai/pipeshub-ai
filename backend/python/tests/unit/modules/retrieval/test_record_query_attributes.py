"""Attribute catalog keys in the record query: the grammar, binding, each row's resolved value, the evaluator, the scan's
prune, and the engine's exact, permission-checked totals over a fake provider. The providers' own prune is tested on
real stores in ``tests/integration/graph_db/test_record_query_attributes_real_backends.py``."""

from __future__ import annotations

import datetime as dt
import json
import random
from typing import Any

import pytest
from pydantic import ValidationError

from app.modules.attributes.claims import (
    MAX_STORED_VALUES,
    Unreadable,
    encode_map,
    unreadable,
)
from app.modules.attributes.definition import (
    ApplicabilityContext,
    AttributeDefinition,
    AttributeType,
    Cardinality,
    ClaimMethod,
    Visibility,
)
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import (
    NO_VALUE,
    VALUE_UNKNOWN,
    _group_keys,
    _settle_carried,
    evaluate,
    settle,
    tally,
)
from app.modules.retrieval.record_query.model import FieldCondition, RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from app.services.graph_db.common.record_query_fragments import (
    stamp_needles,
    stamp_prefix,
)
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
)
from app.utils.clock import now_ms, use_clock, use_monotonic

JIRA = "jira1"
SEVERITY = f"{JIRA}/customfield_10050"
POINTS = f"{JIRA}/customfield_10016"
SHIP = f"{JIRA}/customfield_10070"
TEAMS = f"{JIRA}/customfield_10080"
#: 2026-12-20 10:00 UTC.
NOW = int(dt.datetime(2026, 12, 20, 10, tzinfo=dt.UTC).timestamp() * 1000)
DAY = 86_400_000


def _day(text: str) -> int:
    return int(dt.datetime.fromisoformat(text).replace(tzinfo=dt.UTC).timestamp() * 1000)


def _definition(key: str, label: str, kind: AttributeType, **kw: Any) -> AttributeDefinition:  # noqa: ANN401
    connector = key.partition("/")[0]
    return AttributeDefinition(key=key, label=label, type=kind, connector_name="JIRA", connector_id=connector, **kw)


DEFS = {
    SEVERITY: _definition(SEVERITY, "Severity", AttributeType.KEYWORD),
    POINTS: _definition(POINTS, "Story points", AttributeType.NUMBER),
    SHIP: _definition(SHIP, "Ship date", AttributeType.DATE),
    TEAMS: _definition(TEAMS, "Teams", AttributeType.KEYWORD, cardinality=Cardinality.MANY),
}


def _binding(*keys: str, defs: dict[str, AttributeDefinition] | None = None) -> attr.AttributeBinding:
    defs = defs or DEFS
    return attr.AttributeBinding({k: defs[k] for k in keys}, frozenset(keys))


def _row(i: int, values: dict[str, Any] | None, *, connector: str = JIRA, priority: str = "HIGH",
         due: int | None = None, claims_mode: bool = False, read_at: int | None = None,
         extracted: dict[str, Any] | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "_key": f"r{i:03d}", "recordName": f"Issue {i}", "recordType": "TICKET", "connectorName": "JIRA",
        "connectorId": connector, "recordGroupId": "proj", "createdAt": NOW - i, "updatedAt": NOW - i,
        "ticket": {"status": "OPEN", "priority": priority, "dueAt": due},
        "people": [], "organizations": [], "links": [], "contentRev": "cr1",
        "sourceAttributes": json.dumps(values, sort_keys=True) if values else None,
    }
    if claims_mode:
        row["sourceVersion"] = 100
        row["valuesAsOf"] = encode_map({"1": read_at if read_at is not None else 100})
    if extracted:
        row["extractedAttributes"] = json.dumps(extracted)
    return row


def _stamp_shown_current(row: dict[str, Any], chunk: int) -> bool:
    """The stores' ``stamp_current``, over the same stored text."""
    stamps, version = row.get("valuesAsOf") or "", row.get("sourceVersion")
    if version is None:
        return not stamps or stamp_prefix(chunk) in stamps
    return any(n in stamps for n in stamp_needles(chunk, version))


class FakeProvider:
    """Newest first; applies the connector scope and the attribute prune as the providers do (``Pushdown.attributes``:
    the source text holds the key and one of the values in lower case, the extracted text names the key, or the stored
    text does not show the chunk's stamp is current)."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.pushed: list[dict[str, Any]] = []
        self.row_reads = 0

    def _kept(self, row: dict[str, Any], entry: dict[str, Any]) -> bool:
        source = row.get("sourceAttributes") or ""
        if entry["needle"] in source and (not entry["values"] or any(v in source.lower() for v in entry["values"])):
            return True
        if entry["needle"] in (row.get("extractedAttributes") or ""):
            return True
        return entry["chunk"] is not None and not _stamp_shown_current(row, entry["chunk"])

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        pushed = kw["pushdown"]
        self.pushed.append(pushed)
        rows = [r for r in self.rows if r["connectorId"] in kw["connector_ids"]]
        for ids in pushed.get("records", []):
            rows = [r for r in rows if r["_key"] in ids]
        for entry in pushed.get("attributes", []):
            rows = [r for r in rows if self._kept(r, entry)]
        for branches in pushed.get("any_attributes", []):
            rows = [r for r in rows if any(self._kept(r, entry) for entry in branches)]
        rows.sort(key=lambda r: (-r["updatedAt"], r["_key"]))
        capped = len(rows) > kw["scan_cap"]
        return RecordCandidates([CandidateKey(r["_key"], r["updatedAt"]) for r in rows[: kw["scan_cap"]]], capped=capped)

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        record_ids = list(admitted.ids)
        self.row_reads += 1
        by_id = {r["_key"]: r for r in self.rows}
        return [dict(by_id[i]) for i in record_ids if i in by_id]


CONTEXT = EntityAccessContext(
    org_id="org", user_key="u", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({JIRA, "zd"}),
    record_group_ids=frozenset(), app_names={JIRA: "Jira", "zd": "Zendesk"},
)


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    allowed: set[str] = set()

    async def admitted(provider: object, context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in allowed)

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    return allowed


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


# --- the grammar --------------------------------------------------------------------------------------------------


def test_a_catalog_key_is_a_field_in_where_group_by_aggregate_and_describe() -> None:
    query = q(where=[{"field": SEVERITY, "in": ["High"]}, {"field": POINTS, "from": 3}],
              group_by={"field": TEAMS}, aggregate={"op": "sum", "field": POINTS}, describe=[SHIP, "severity"])
    assert query.attribute_keys == [SEVERITY, POINTS, TEAMS, SHIP]
    assert query.attribute_lookups == ["severity"]


@pytest.mark.parametrize("cond", [
    {"field": SEVERITY},
    {"field": SEVERITY, "in": []},
    {"field": SEVERITY, "in": ["High"], "from": 1},
    {"field": SEVERITY, "missing": True, "in": ["High"]},
    {"field": POINTS, "from": "soon"},
    {"field": "nosuchfield", "in": ["x"]},
    {"field": "due", "to": "today-2h"},
])
def test_a_malformed_condition_is_refused_before_any_database_work(cond: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        q(where=[cond])


def test_missing_false_asks_for_a_value_on_a_declared_field_too() -> None:
    row = _row(1, None, due=NOW)
    assert evaluate(FieldCondition.model_validate({"field": "due", "missing": False}), row).value is True
    assert evaluate(FieldCondition.model_validate({"field": "resolved", "missing": False}), row).value is False


# --- relative dates and the clock ---------------------------------------------------------------------------------


def test_today_is_a_whole_day_in_the_askers_zone_and_now_an_instant() -> None:
    utc = TimeAnchor(NOW)
    assert utc.resolve("today", end=False) == _day("2026-12-20")
    assert utc.resolve("today-1d", end=True) == _day("2026-12-20") - 1
    assert utc.resolve("now-24h", end=False) == NOW - DAY
    assert utc.resolve(" Today + 1w ", end=False) == _day("2026-12-27")
    # 10:00 UTC is already the 21st in Auckland.
    auckland = TimeAnchor.current(current_time="2026-12-20T23:00:00+13:00", timezone="Pacific/Auckland")
    assert auckland.now_ms == NOW
    local_day = dt.datetime(2026, 12, 20, tzinfo=auckland.tz)
    assert auckland.resolve("today", end=False) == int(local_day.timestamp() * 1000)


def test_the_clock_seam_pins_now_and_an_unreadable_request_time_falls_back_to_it() -> None:
    with use_clock(NOW):
        assert now_ms() == NOW
        assert TimeAnchor.current(current_time="not a time").now_ms == NOW
        assert str(TimeAnchor.current(timezone="No/Such_Zone").tz) == "UTC"
    assert now_ms() != NOW


def test_one_anchor_holds_for_every_relative_bound_of_a_query() -> None:
    query = q(where=[{"field": "due", "to": "today-1d"}, {"any_of": [{"field": SHIP, "from": "now"}]}])
    query.anchor_time(TimeAnchor(NOW))
    query.anchor_time(TimeAnchor(NOW + 5 * DAY))
    assert query.where[0].bounds_ms() == (None, _day("2026-12-20") - 1)
    assert query.where[1].any_of[0].bounds_ms() == (NOW, None)


# --- binding ------------------------------------------------------------------------------------------------------


def test_a_key_outside_the_askers_view_is_one_unknown_attribute_whatever_the_reason() -> None:
    restricted = _definition(f"{JIRA}/customfield_1", "Salary band", AttributeType.KEYWORD,
                             visibility=Visibility.RESTRICTED)
    other = _definition("hidden/customfield_2", "Codename", AttributeType.KEYWORD)
    view = attr.visible([*DEFS.values(), restricted, other], [JIRA])
    messages = set()
    for key in (restricted.key, other.key, f"{JIRA}/customfield_404"):
        with pytest.raises(attr.UnknownAttribute) as raised:
            attr.bind(q(where=[{"field": key, "in": ["x"]}]), view)
        messages.add(str(raised.value).replace(key, "<k>"))
    assert len(messages) == 1


@pytest.mark.parametrize(("query", "message"), [
    ({"where": [{"field": POINTS, "in": ["3"]}]}, "from"),
    ({"where": [{"field": SEVERITY, "from": 1}]}, '"in"'),
    ({"where": [{"field": SHIP, "from": 5}]}, "date"),
    ({"where": [{"field": SHIP, "from": "3"}]}, "date"),  # number text passes the grammar but is no date
    ({"where": [{"field": SHIP, "to": "1e3"}]}, "date"),
    ({"group_by": {"field": POINTS}}, "grouped"),
    ({"aggregate": {"op": "sum", "field": SEVERITY}}, "number"),
])
def test_a_key_used_against_its_type_is_refused_with_the_rule(query: dict[str, Any], message: str) -> None:
    with pytest.raises(attr.AttributeQueryError, match=message):
        attr.bind(q(**query), DEFS)


def test_a_date_key_keeps_its_written_and_relative_bounds() -> None:
    query = q(where=[{"field": SHIP, "from": "2026-12-01", "to": "today+7d"}])
    attr.bind(query, DEFS)
    assert (query.where[0].from_, query.where[0].to) == ("2026-12-01", "today+7d")


def test_binding_reads_number_bounds_and_enum_labels_as_stored() -> None:
    enum = _definition(f"{JIRA}/customfield_7", "Tier", AttributeType.ENUM, enum_values=(("opt:1", "Gold"),))
    query = q(where=[{"field": POINTS, "from": "3", "to": 8}, {"field": enum.key, "in": ["gold", "opt:1", "Tin"]}])
    attr.bind(query, {**DEFS, enum.key: enum})
    assert query.where[0].from_ == 3.0
    assert query.where[1].in_ == ["opt:1", "opt:1", "Tin"]


# --- one row's values ---------------------------------------------------------------------------------------------


def test_a_row_leaves_resolution_without_any_claim_map() -> None:
    row = _row(1, {SEVERITY: "High", "jira1/customfield_secret": "x"}, claims_mode=True,
               extracted={"x@1": {SEVERITY: [{"v": "Low", "c": 0.9, "x": "x@1", "r": "auto", "cr": "cr1"}]}})
    out = attr.resolve_row(row, _binding(SEVERITY))
    for name in ("sourceAttributes", "extractedAttributes", "valuesAsOf", "sourceVersion"):
        assert name not in out
    assert out[attr.VALUES] == {SEVERITY: "High"}
    assert "customfield_secret" not in json.dumps(out)
    assert "sourceAttributes" not in attr.resolve_row(dict(row), None)


def test_a_map_written_with_the_record_is_current_and_a_chunk_read_before_the_last_change_is_unknown() -> None:
    legacy = attr.resolve_row(_row(1, {SEVERITY: "High"}), _binding(SEVERITY))
    assert legacy[attr.VALUES] == {SEVERITY: "High"}
    stale = attr.resolve_row(_row(2, {SEVERITY: "High"}, claims_mode=True, read_at=50), _binding(SEVERITY))
    assert stale[attr.VALUES] == {} and stale[attr.UNKNOWN] == [SEVERITY]
    never_read = _row(3, None, claims_mode=True)
    never_read["valuesAsOf"] = None
    assert attr.resolve_row(never_read, _binding(SEVERITY))[attr.UNKNOWN] == [SEVERITY]
    absent = attr.resolve_row(_row(4, {POINTS: 3}, claims_mode=True), _binding(SEVERITY))
    assert absent[attr.ABSENT] == [SEVERITY]


@pytest.mark.parametrize(("source", "extracted"), [({SEVERITY: "High"}, "[1]"), ({SEVERITY: "High"}, "{not json")])
def test_a_readable_source_map_names_its_keys_when_the_extracted_map_is_unreadable(
    source: dict[str, Any], extracted: str,
) -> None:
    """The holder evidence is each map's own: a corrupt extracted map hides no key the source map names, while every
    value stays unknown, since which claim would win cannot be read."""
    row = _row(1, source, claims_mode=True)
    row["extractedAttributes"] = extracted
    out = attr.resolve_row(row, _binding(SEVERITY, POINTS))
    assert out[attr.NAMED] == [SEVERITY]
    assert out[attr.VALUES] == {} and sorted(out[attr.UNKNOWN]) == sorted([SEVERITY, POINTS])


def test_a_record_of_another_connector_is_outside_the_key_and_an_unreadable_map_is_unknown() -> None:
    other = attr.resolve_row(_row(1, {SEVERITY: "High"}, connector="zd"), _binding(SEVERITY))
    assert not attr.applies(other, SEVERITY)
    broken = _row(2, None)
    broken["sourceAttributes"] = "[not a map"
    assert attr.resolve_row(broken, _binding(SEVERITY))[attr.UNKNOWN] == [SEVERITY]


def test_an_extracted_value_answers_only_where_the_key_takes_extraction_and_is_flagged() -> None:
    extracted_def = _definition(SEVERITY, "Severity", AttributeType.KEYWORD,
                                claim_methods=(ClaimMethod.CONNECTOR, ClaimMethod.EXTRACTED))
    claims = {"x@1": {SEVERITY: [{"v": "Low", "c": 0.9, "x": "x@1", "r": "auto", "cr": "cr1"}]}}
    row = _row(1, None, extracted=claims)
    out = attr.resolve_row(row, attr.AttributeBinding({SEVERITY: extracted_def}, frozenset({SEVERITY})))
    assert out[attr.VALUES] == {SEVERITY: "Low"} and out[attr.EXTRACTED] == [SEVERITY]
    assert attr.resolve_row(_row(1, None, extracted=claims), _binding(SEVERITY))[attr.VALUES] == {}


# --- the evaluator ------------------------------------------------------------------------------------------------


def _resolved(values: dict[str, Any] | None, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
    return attr.resolve_row(_row(1, values, **kw), _binding(*DEFS))


@pytest.mark.parametrize(("cond", "values", "expected"), [
    ({"field": SEVERITY, "in": ["High"]}, {SEVERITY: "High"}, True),
    ({"field": SEVERITY, "in": ["high"]}, {SEVERITY: "High"}, False),  # exact, case included
    ({"field": SEVERITY, "in": ["High"]}, {SEVERITY: " High "}, True),  # canonical: trimmed
    ({"field": SEVERITY, "in": ["High"]}, {}, False),  # absent is a miss
    ({"field": SEVERITY, "missing": True}, {}, True),
    ({"field": SEVERITY, "missing": False}, {}, False),
    ({"field": TEAMS, "in": ["Core"]}, {TEAMS: ["Web", "Core"]}, True),
    ({"field": POINTS, "from": 3, "to": 5}, {POINTS: 5}, True),
    ({"field": POINTS, "from": 3, "to": 5}, {POINTS: "8"}, False),
    ({"field": SHIP, "to": "today-1d"}, {SHIP: "2026-12-19"}, True),
    ({"field": SHIP, "to": "today-1d"}, {SHIP: "2026-12-20"}, False),
    ({"field": SHIP, "from": "2026-12-01", "to": "2026-12-31"}, {SHIP: "2026-12-31T23:00:00Z"}, True),
])
def test_attribute_conditions_decide_on_the_resolved_value(cond: dict[str, Any], values: dict[str, Any],
                                                           expected: bool) -> None:
    condition = FieldCondition.model_validate(cond)
    condition.anchor(TimeAnchor(NOW))
    assert evaluate(condition, _resolved(values)).value is expected


def test_unknown_is_neither_a_match_nor_a_miss_and_another_connector_is_never_missing() -> None:
    stale = _resolved({SEVERITY: "High"}, claims_mode=True, read_at=1)
    for cond in ({"field": SEVERITY, "in": ["High"]}, {"field": SEVERITY, "missing": True}):
        verdict = evaluate(FieldCondition.model_validate(cond), stale)
        assert verdict.value is None and verdict.unknown_fields == {SEVERITY}
    # Another connector's record is outside the key: left out of the condition and counted as such, never missing.
    other = _resolved({SEVERITY: "High"}, connector="zd")
    for cond in ({"field": SEVERITY, "missing": True}, {"field": SEVERITY, "in": ["High"]}):
        verdict = settle([FieldCondition.model_validate(cond)], other)
        assert (verdict.value, verdict.never_carried, verdict.absent) == (False, frozenset({SEVERITY}), frozenset())


# --- the scan's prune ---------------------------------------------------------------------------------------------


def test_a_condition_that_must_hold_prunes_by_its_key_and_ascii_values_only() -> None:
    pushed = pushdown(q(where=[{"field": SEVERITY, "in": ["High", "Critical"]}, {"field": POINTS, "from": 3},
                               {"field": TEAMS, "in": ["Équipe"]}, {"field": SHIP, "missing": True},
                               {"field": SHIP, "missing": False}]), _binding(*DEFS))
    assert pushed["attributes"] == [
        # A record holding an unreadable value is kept for any asked value: it is unknown, never a known miss.
        {"needle": f'"{SEVERITY}":', "values": ['"$unreadable":', "critical", "high"], "chunk": 1},
        {"needle": f'"{POINTS}":', "values": [], "chunk": 1},
        {"needle": f'"{TEAMS}":', "values": [], "chunk": 1},
        {"needle": f'"{SHIP}":', "values": [], "chunk": 1},
    ]


def test_a_pushed_key_carries_its_stored_chunk_and_one_with_no_connector_value_none() -> None:
    placed = _definition(SEVERITY, "Severity", AttributeType.KEYWORD, values_chunk=3)
    extracted = _definition(POINTS, "Story points", AttributeType.NUMBER, claim_methods=(ClaimMethod.EXTRACTED,))
    binding = attr.AttributeBinding({SEVERITY: placed, POINTS: extracted}, frozenset({SEVERITY, POINTS}))
    pushed = pushdown(q(where=[{"field": SEVERITY, "in": ["High"]}, {"field": POINTS, "from": 1},
                               {"any_of": [{"field": SEVERITY, "missing": False}, {"field": POINTS, "from": 1}]}]),
                      binding)
    assert [a["chunk"] for a in pushed["attributes"]] == [3, None]
    assert pushed["any_attributes"] == [[{"needle": f'"{POINTS}":', "values": [], "chunk": None},
                                         {"needle": f'"{SEVERITY}":', "values": [], "chunk": 3}]]
    assert "attributes" not in pushdown(q(where=[{"field": SEVERITY, "in": ["High"]}]))  # nothing bound: no prune


def test_the_stamp_fragments_needle_is_in_the_stored_map_exactly_when_the_stamp_equals_the_version() -> None:
    def shown(stamps: dict[str, Any], chunk: int = 1, version: object = 100) -> bool:
        return any(n in (encode_map(stamps) or "") for n in stamp_needles(chunk, version))

    assert shown({"1": 100}) and shown({"1": 100, "2": 7}) and shown({"0": 5, "1": 100})
    assert not shown({"1": 1000}) and not shown({"11": 100}) and not shown({"1": 100.0}) and not shown({"2": 100})
    assert not shown({"1": 10}) and not shown({"1": 99})
    assert stamp_prefix(1) in (encode_map({"1": 3}) or "") and stamp_prefix(1) not in (encode_map({"11": 3}) or "")


@pytest.mark.parametrize(("stamps", "version", "kept"), [
    ({"1": 50}, 100, True),  # read before the last change, holds another value
    ({"2": 100}, 100, True),  # chunk 1 never read
    ({"1": 100}, 100, False),  # current: a known miss
    ({"1": 200}, 100, True),  # a stamp above the version is not shown equal: kept, never wrongly dropped
])
def test_the_prune_drops_a_record_only_when_its_miss_is_proven(stamps: dict[str, Any], version: int,
                                                               kept: bool) -> None:
    row = _row(1, {SEVERITY: "Low"})
    row["sourceVersion"], row["valuesAsOf"] = version, encode_map(stamps)
    entry = pushdown(q(where=[{"field": SEVERITY, "in": ["High"]}]), _binding(SEVERITY))["attributes"][0]
    assert FakeProvider([])._kept(row, entry) is kept
    draft = _row(2, None, extracted={"x@1": {SEVERITY: [{"v": "Low", "r": "draft"}]}})
    draft["sourceVersion"], draft["valuesAsOf"] = 100, encode_map({"1": 100})
    assert FakeProvider([])._kept(draft, entry)  # the extracted claims name the key: the evaluator judges them


def test_a_nested_or_negated_attribute_condition_prunes_nothing() -> None:
    query = q(where=[{"not": {"field": SEVERITY, "in": ["High"]}}, {"any_of": [{"field": POINTS, "from": 1}]}])
    assert "attributes" not in pushdown(query, _binding(*DEFS))


# --- the engine ---------------------------------------------------------------------------------------------------


def _world() -> list[dict[str, Any]]:
    return [
        _row(1, {SEVERITY: "High", POINTS: 3, TEAMS: ["Web"]}, due=_day("2026-12-01")),
        _row(2, {SEVERITY: "High", POINTS: 5}, due=_day("2026-12-25")),
        _row(3, {SEVERITY: "Low", POINTS: 8, TEAMS: ["Web", "Core"]}, due=_day("2026-12-19"), priority="LOW"),
        _row(4, {SEVERITY: "High"}, claims_mode=True, read_at=1, due=_day("2026-11-01")),  # stale: unknown
        _row(5, {SEVERITY: "High", POINTS: 13}, due=_day("2026-12-19")),  # unreadable
        _row(6, None, due=_day("2026-12-18")),
        _row(7, {SEVERITY: "High"}, connector="zd"),  # another connector's record
    ]


async def _run(provider: FakeProvider, query: RecordQuery, *keys: str, **kw: Any) -> Any:  # noqa: ANN401
    with use_clock(NOW):
        return await engine.run_record_query(provider, CONTEXT, query, attributes=_binding(*keys),
                                             people_and_companies=True, **kw)


async def test_how_many_high_priority_tickets_are_past_due_exactly_and_only_readable_ones(readable: set[str]) -> None:
    readable.update({"r001", "r002", "r003", "r004", "r006", "r007"})
    provider = FakeProvider(_world())
    query = q(where=[{"field": "priority", "in": ["HIGH"]}, {"field": "due", "to": "today-1d"},
                     {"field": "state_category", "in": ["open", "in_progress", "not_started"]}], limit=0)
    result = await _run(provider, query)
    assert (result.total, result.approximate) == (3, False)  # r001, r004, r006; r005 unreadable; r002 due later
    with_severity = q(where=[*query.where, {"field": SEVERITY, "in": ["High"]}], limit=0)
    result = await _run(FakeProvider(_world()), with_severity, SEVERITY)
    assert result.total == 1  # r001; r004 is unknown, r006 holds no severity
    assert result.unknown == {SEVERITY: 1}


async def test_a_key_narrows_the_scan_to_its_connector_and_its_holders(readable: set[str]) -> None:
    readable.update(r["_key"] for r in _world())
    provider = FakeProvider(_world())
    result = await _run(provider, q(where=[{"field": SEVERITY, "in": ["High"]}]), SEVERITY)
    assert sorted(r["record_id"] for r in result.rows) == ["r001", "r002", "r005"]
    assert result.unknown == {SEVERITY: 1}
    assert provider.pushed[0]["attributes"][0]["values"] == ['"$unreadable":', "high"]


async def test_rows_carry_bound_values_and_never_a_claim_map(readable: set[str]) -> None:
    readable.update(r["_key"] for r in _world())
    result = await _run(FakeProvider(_world()), q(where=[{"field": POINTS, "from": 4}], text={"about": "x"}), POINTS)
    shown = json.dumps([*result.rows, *result.matched_rows])
    assert "sourceAttributes" not in shown and "valuesAsOf" not in shown and "Severity" not in shown
    assert {r["record_id"]: r["attributes"] for r in result.rows} == {
        "r002": {POINTS: 5}, "r003": {POINTS: 8}, "r005": {POINTS: 13}}


async def test_group_sum_and_describe_on_keys_count_only_readable_matches(readable: set[str]) -> None:
    readable.update({"r001", "r002", "r003", "r004", "r006"})
    query = q(where=[{"field": SEVERITY, "missing": False}], group_by={"field": SEVERITY},
              aggregate={"op": "sum", "field": POINTS}, describe=[TEAMS, POINTS])
    result = await _run(FakeProvider(_world()), query, SEVERITY, POINTS, TEAMS)
    assert [(g.key, g.count, g.value) for g in result.groups] == [("High", 2, 8.0), ("Low", 1, 8.0)]
    assert result.value == 16.0
    teams, points = result.attribute_summaries[TEAMS], result.attribute_summaries[POINTS]
    assert (teams.holders, teams.values) == (2, [("Web", 2), ("Core", 1)])
    assert (points.low, points.high) == (3.0, 8.0)


async def test_a_value_extraction_decided_is_labelled(readable: set[str]) -> None:
    extracted_def = _definition(SEVERITY, "Severity", AttributeType.KEYWORD,
                                claim_methods=(ClaimMethod.CONNECTOR, ClaimMethod.EXTRACTED))
    rows = [_row(1, None, extracted={"x@1": {SEVERITY: [{"v": "High", "c": 0.9, "x": "x@1", "r": "auto", "cr": "cr1"}]}}),
            _row(2, {SEVERITY: "High"})]
    readable.update({"r001", "r002"})
    with use_clock(NOW):
        result = await engine.run_record_query(
            FakeProvider(rows), CONTEXT, q(where=[{"field": SEVERITY, "in": ["High"]}]),
            attributes=attr.AttributeBinding({SEVERITY: extracted_def}, frozenset({SEVERITY})))
    assert (result.total, result.includes_extracted) == (2, True)
    with use_clock(NOW):
        described = await engine.run_record_query(
            FakeProvider(rows), CONTEXT, q(where=[{"field": SEVERITY, "in": ["High"]}], describe=[SEVERITY]),
            attributes=attr.AttributeBinding({SEVERITY: extracted_def}, frozenset({SEVERITY})))
    # Also described, the key still decided the match.
    assert (described.total, described.includes_extracted) == (2, True)
    plain = await _run(FakeProvider([rows[1]]), q(where=[{"field": SEVERITY, "in": ["High"]}]), SEVERITY)
    assert plain.includes_extracted is False


async def test_the_prune_keeps_records_whose_values_were_never_read_for_the_unknown_count(readable: set[str]) -> None:
    unread = _row(9, None, claims_mode=True)
    unread["valuesAsOf"] = None
    readable.add("r009")
    result = await _run(FakeProvider([unread]), q(where=[{"field": SEVERITY, "in": ["High"]}]), SEVERITY)
    assert (result.total, result.unknown) == (0, {SEVERITY: 1})


def test_the_graph_answers_every_key_until_the_index_has_a_reader() -> None:
    assert attr.route(_binding(SEVERITY)) == (attr.Route.GRAPH, attr.RouteReason.NO_INDEX_READER)


@pytest.mark.parametrize(("zone", "at", "today"), [
    ("UTC", "2026-12-20T10:00:00+00:00", "2026-12-20"),
    ("America/Los_Angeles", "2026-12-20T07:59:59+00:00", "2026-12-19"),
    ("America/Los_Angeles", "2026-12-20T08:00:00+00:00", "2026-12-20"),
    ("Asia/Kolkata", "2026-12-20T18:30:00+00:00", "2026-12-21"),
    ("Pacific/Kiritimati", "2026-12-20T09:59:59+00:00", "2026-12-20"),
    ("Pacific/Kiritimati", "2026-12-20T10:00:00+00:00", "2026-12-21"),
])
def test_a_calendar_date_is_compared_with_the_askers_date_and_a_time_with_their_local_day(
    zone: str, at: str, today: str,
) -> None:
    anchor = TimeAnchor.current(current_time=at, timezone=zone)
    assert anchor.day("today-1d") == dt.date.fromisoformat(today) - dt.timedelta(days=1)
    assert anchor.day("now-1d") is None
    cond = FieldCondition.model_validate({"field": "due", "from": "today", "to": "today"})
    cond.anchor(anchor)
    assert cond.bounds_ms(calendar=True) == (_day(today), _day(today) + DAY - 1)
    local_midnight = int(dt.datetime.combine(dt.date.fromisoformat(today), dt.time(), tzinfo=anchor.tz).timestamp()
                         * 1000)
    assert cond.bounds_ms() == (local_midnight, local_midnight + DAY - 1)


@pytest.mark.parametrize(("value", "written", "expected"), [
    (_day("2026-12-19"), "2026-12-19", True),  # a due date: yesterday for an asker in Los Angeles at 10:00 UTC
    (_day("2026-12-20"), "2026-12-20", False),  # due today there, never past due
    (_day("2026-12-20") + 7 * 3_600_000, "2026-12-20T07:00:00Z", True),  # a due time: 23:00 on the 19th there
])
def test_past_due_for_an_asker_west_of_utc(value: int, written: str, expected: bool) -> None:
    anchor = TimeAnchor.current(current_time="2026-12-20T10:00:00+00:00", timezone="America/Los_Angeles")
    for cond, row in (
        (FieldCondition.model_validate({"field": "due", "to": "today-1d"}), _row(1, None, due=value)),
        (FieldCondition.model_validate({"field": SHIP, "to": "today-1d"}),
         attr.resolve_row(_row(1, {SHIP: written}), _binding(SHIP))),
    ):
        cond.anchor(anchor)
        assert evaluate(cond, row).value is expected, cond.field


def test_an_inclusive_from_keeps_the_bound_itself() -> None:
    row = attr.resolve_row(_row(1, {POINTS: 3, SHIP: "2026-12-20"}), _binding(POINTS, SHIP))
    assert evaluate(FieldCondition.model_validate({"field": POINTS, "from": 3}), row).value is True
    on_day = FieldCondition.model_validate({"field": SHIP, "from": "today"})
    on_day.anchor(TimeAnchor(NOW))
    assert evaluate(on_day, row).value is True
    assert evaluate(FieldCondition.model_validate({"field": SHIP, "from": "2026-12-20"}), row).value is True


def test_a_multi_select_value_matches_on_a_later_value_too() -> None:
    row = attr.resolve_row(_row(1, {TEAMS: ["Core", "Data", "Web"]}), _binding(TEAMS))
    for value in ("Core", "Data", "Web"):
        assert evaluate(FieldCondition.model_validate({"field": TEAMS, "in": [value]}), row).value is True


@pytest.mark.parametrize(("written", "calendar"), [
    ("2026-12-20", True),
    (" 2026-12-20 ", True),
    ("2026-12-20T00:00:00Z", False),  # a time that happens to be UTC midnight stays a time
    ("2026-12-20T00:00:00.000+0000", False),
    (_day("2026-12-20"), False),  # epoch ms says nothing of a date alone
])
def test_a_date_key_is_a_calendar_date_only_when_written_as_a_date_alone(written: object, calendar: bool) -> None:
    row = attr.resolve_row(_row(1, {SHIP: written}), _binding(SHIP))
    assert attr.is_calendar(row, SHIP) is calendar
    # Los Angeles, 10:00 UTC on the 20th: the date the 20th is due today; the instant 00:00Z is the evening of the 19th.
    cond = FieldCondition.model_validate({"field": SHIP, "to": "today-1d"})
    cond.anchor(TimeAnchor.current(current_time="2026-12-20T10:00:00+00:00", timezone="America/Los_Angeles"))
    assert evaluate(cond, row).value is not calendar


@pytest.mark.parametrize("field", ["created", "updated"])
def test_a_time_field_at_utc_midnight_stays_an_instant(field: str) -> None:
    # 00:00Z on the 20th is 16:00 on the 19th in Los Angeles: not today there.
    row = _row(1, None)
    row["createdAt"] = row["updatedAt"] = _day("2026-12-20")
    cond = FieldCondition.model_validate({"field": field, "from": "today"})
    cond.anchor(TimeAnchor.current(current_time="2026-12-20T10:00:00+00:00", timezone="America/Los_Angeles"))
    assert evaluate(cond, row).value is False
    yesterday = FieldCondition.model_validate({"field": field, "to": "today-1d"})
    yesterday.anchor(TimeAnchor.current(current_time="2026-12-20T10:00:00+00:00", timezone="America/Los_Angeles"))
    assert evaluate(yesterday, row).value is True


async def test_a_rescan_gets_what_is_left_of_the_deadline_and_the_scan_ends_within_it(readable: set[str]) -> None:
    provider = FakeProvider([_row(i, {SEVERITY: "High"}) for i in range(1, 200)])  # none readable: every rescan runs
    now, reads = [1_000.0], []
    scans = provider.get_record_query_candidates

    async def timed(org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        reads.append((now[0], kw["timeout_seconds"]))
        now[0] += 3  # each read takes three seconds
        return await scans(org_id, **kw)

    provider.get_record_query_candidates = timed
    query = q(where=[{"field": SEVERITY, "missing": False}], limit=0)
    with use_monotonic(lambda: now[0]):
        await engine.run_record_query(provider, CONTEXT, query, attributes=_binding(SEVERITY), anchor=TimeAnchor(NOW),
                                      scan_cap=1, until_deadline=True)
    assert len(reads) >= 3
    assert all(later[1] < earlier[1] for earlier, later in zip(reads, reads[1:]))
    started = reads[0][0]
    assert max(at + timeout for at, timeout in reads) <= started + engine.DEADLINE_SECONDS + engine._SERVER_GRACE_SECONDS


async def test_a_scan_that_admits_past_the_cap_and_keeps_fewer_rows_has_not_checked_all(readable: set[str]) -> None:
    # Newest first: one the asker cannot read, one naming the key with no value, then the holder. The rescan admits the
    # last two in one window; only the first is kept, so the holder was read but not returned.
    rows = [_row(1, {SEVERITY: "High"}), _row(2, {SEVERITY: None}), _row(3, {SEVERITY: "High"})]
    readable |= {"r002", "r003"}
    query = q(where=[{"field": SEVERITY, "missing": False}], describe=[SEVERITY], limit=0)
    result = await engine.run_record_query(FakeProvider(rows), CONTEXT, query, attributes=_binding(SEVERITY),
                                           anchor=TimeAnchor(NOW), scan_cap=1, until_deadline=True)
    assert result.checked_all is False


def test_a_claim_map_is_written_in_nfc_so_the_prune_keeps_what_the_reader_matches() -> None:
    # KELVIN SIGN is "K" in NFC: the reader matches it for "K", so the stored text the stores prune by must hold "k".
    assert encode_map({SEVERITY: "\u212a", TEAMS: ["\u212a", {"x": "e\u0301"}]}) == (
        '{"%s":"K","%s":["K",{"x":"\u00e9"}]}' % (SEVERITY, TEAMS))
    row = _row(1, None)
    row["sourceAttributes"] = encode_map({SEVERITY: "\u212a"})
    cond = FieldCondition.model_validate({"field": SEVERITY, "in": ["K"]})
    [entry] = pushdown(q(where=[{"field": SEVERITY, "in": ["K"]}]), _binding(SEVERITY))["attributes"]
    assert FakeProvider([row])._kept(row, entry)
    assert evaluate(cond, attr.resolve_row(row, _binding(SEVERITY))).value is True


def test_a_boolean_value_is_summarized_and_grouped_in_the_form_a_filter_matches() -> None:
    flag = f"{JIRA}/customfield_88"
    rows = [{attr.VALUES: {flag: True}}, {attr.VALUES: {flag: [False, True]}}, {attr.VALUES: {flag: " Web "}}]
    summary = attr.summarize(flag, rows)
    assert summary.values == [("true", 2), ("Web", 1), ("false", 1)]
    for shown, _ in summary.values:
        cond = FieldCondition.model_validate({"field": flag, "in": [shown]})
        assert any(evaluate(cond, row).value for row in rows)
    by = RecordQuery.model_validate({"group_by": {"field": flag}})
    assert [k for row in rows[:2] for k, _ in _group_keys(by, row)] == ["true", "false", "true"]


def test_a_negation_names_an_applicable_key_or_a_synced_empty_list_it_matched_for_having_no_value() -> None:
    not_high = q(where=[{"not": {"field": SEVERITY, "in": ["High"]}}]).where[0]
    held = evaluate(not_high, _resolved({POINTS: 3}))
    assert (held.value, held.included) == (True, frozenset({SEVERITY}))
    # A record of another connector is outside the key: left out of the negation too, lacking nothing.
    other = settle([not_high], _resolved({POINTS: 3}, connector="other"))
    assert (other.value, other.included, other.never_carried) == (False, frozenset(), frozenset({SEVERITY}))
    row = _resolved(None)
    row["ticket"]["labels"] = []
    not_bug = q(where=[{"not": {"field": "labels", "in": ["bug"]}}]).where[0]
    assert evaluate(not_bug, row).included == frozenset({"labels"})
    row["ticket"]["labels"] = ["ops"]
    assert evaluate(not_bug, row).included == frozenset()


# --- a value that could not be read whole -------------------------------------------------------------------------

def _marked(i: int, key: str, *, reason: Unreadable = Unreadable.CUT, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
    row = _row(i, None, **kw)
    row["sourceAttributes"] = encode_map({key: unreadable(reason)})
    return row


@pytest.mark.parametrize("key", list(DEFS))
def test_an_unreadable_value_is_unknown_never_absent_for_every_type(key: str) -> None:
    for claims_mode in (False, True):
        row = attr.resolve_row(_marked(1, key, claims_mode=claims_mode), _binding(*DEFS))
        assert key in row[attr.UNKNOWN] and key not in row[attr.ABSENT] and key not in row[attr.VALUES]
        assert key in row[attr.NAMED]  # the source holds a value for the key: the record is a holder
        bound = {"from": 1} if DEFS[key].type in (AttributeType.NUMBER, AttributeType.DATE) else {"in": ["High"]}
        for cond in ({"field": key, "missing": True}, {"field": key, "missing": False}, {"field": key, **bound}):
            condition = FieldCondition.model_validate(cond)
            condition.anchor(TimeAnchor(NOW))
            verdict = evaluate(condition, row)
            assert verdict.value is None and verdict.unknown_fields == {key}, cond


def test_the_prune_keeps_a_record_holding_an_unreadable_value_for_any_asked_value() -> None:
    entry = pushdown(q(where=[{"field": SEVERITY, "in": ["High"]}]), _binding(SEVERITY))["attributes"][0]
    assert entry["values"] == ['"$unreadable":', "high"]
    row = _marked(1, SEVERITY, claims_mode=True)
    assert FakeProvider([])._kept(row, entry)
    assert not FakeProvider([])._kept(_row(2, {SEVERITY: "Low"}, claims_mode=True), entry)


async def test_in_missing_and_group_by_count_an_unreadable_value_apart(readable: set[str]) -> None:
    rows = [_row(1, {TEAMS: ["Web"]}, claims_mode=True), _row(2, None, claims_mode=True),
            _marked(3, TEAMS, reason=Unreadable.OVER_CAP, claims_mode=True),
            _marked(4, TEAMS, reason=Unreadable.GROUP, claims_mode=True)]
    readable.update(r["_key"] for r in rows)
    matched = await _run(FakeProvider(rows), q(where=[{"field": TEAMS, "in": ["Core"]}], limit=0), TEAMS)
    assert (matched.total, matched.unknown) == (0, {TEAMS: 2})
    empty = await _run(FakeProvider(rows), q(where=[{"field": TEAMS, "missing": True}], limit=0), TEAMS)
    assert (empty.total, empty.unknown) == (1, {TEAMS: 2})  # r002 alone holds no value
    held = await _run(FakeProvider(rows), q(where=[{"field": TEAMS, "missing": False}], limit=0), TEAMS)
    assert (held.total, held.unknown) == (1, {TEAMS: 2})
    grouped = await _run(FakeProvider(rows), q(group_by={"field": TEAMS}, limit=0), TEAMS)
    assert [(g.key, g.count) for g in grouped.groups] == [("Web", 1)]
    # r002 holds no value; the marked records may hold any value, so they are neither in a group nor "(no value)".
    assert [(g.key, g.count) for g in grouped.unassigned] == [(NO_VALUE, 1), (VALUE_UNKNOWN, 2)]
    assert grouped.other_groups_at_least


def test_a_list_past_the_stored_bound_is_unknown_on_the_graph_path_too() -> None:
    row = attr.resolve_row(_row(1, {TEAMS: [f"t{i}" for i in range(MAX_STORED_VALUES + 1)]}), _binding(TEAMS))
    assert TEAMS in row[attr.UNKNOWN] and TEAMS not in row[attr.VALUES]


@pytest.mark.parametrize("op", ["sum", "avg", "min", "max"])
async def test_an_aggregate_counts_an_unreadable_value_apart_from_a_record_holding_none(
    readable: set[str], op: str,
) -> None:
    rows = [_row(1, {POINTS: 3, SEVERITY: "High"}, claims_mode=True), _row(2, {POINTS: 5, SEVERITY: "High"}, claims_mode=True),
            _row(3, {SEVERITY: "High"}, claims_mode=True), _row(4, None, claims_mode=True)]
    rows[3]["sourceAttributes"] = encode_map({POINTS: unreadable(Unreadable.READ_FAILED), SEVERITY: "Low"})
    readable.update(r["_key"] for r in rows)
    result = await _run(FakeProvider(rows), q(aggregate={"op": op, "field": POINTS}, limit=0), POINTS, SEVERITY)
    assert result.value == {"sum": 8.0, "avg": 4.0, "min": 3.0, "max": 5.0}[op]
    # r003 holds no points; r004 holds a value that could not be read, which is not "does not carry".
    assert (result.value_missing, result.value_unknown) == (1, 1)
    grouped = await _run(FakeProvider(rows), q(aggregate={"op": op, "field": POINTS}, group_by={"field": SEVERITY},
                                               limit=0), POINTS, SEVERITY)
    by_key = {g.key: (g.count, g.value_unknown) for g in grouped.groups}
    assert by_key == {"High": (3, 0), "Low": (1, 1)}


@pytest.mark.parametrize("where", [
    [{"field": SEVERITY, "missing": False}],
    [{"field": SEVERITY, "in": ["High"]}],
])
async def test_the_scan_prune_and_the_evaluator_agree_on_records_whose_applicability_is_unknown(
        readable: set[str], where: list[dict[str, Any]]) -> None:
    """A context naming an issue type the row does not carry leaves the empty tickets' applicability unknown. A value
    condition or ``missing: false`` prunes them in the scan; the same condition under a double negation (which prunes
    nothing) reaches the evaluator with them. Both give the same exact total with nothing unknown: holding no value,
    neither ticket can match, whether the key applies to it or not. ``missing: true`` cannot tell them apart."""
    readable.update({"r001", "r002", "r003"})
    bug_only = _definition(SEVERITY, "Severity", AttributeType.KEYWORD,
                           applicability=(ApplicabilityContext(connector=JIRA, record_type="10004"),))
    binding = attr.AttributeBinding({SEVERITY: bug_only}, frozenset({SEVERITY}))

    async def run(query_where: list[dict[str, Any]]) -> tuple[set[str], dict[str, int], int | None, int]:
        provider = FakeProvider([_row(1, {SEVERITY: "High"}), _row(2, None), _row(3, None)])
        with use_clock(NOW):
            result = await engine.run_record_query(provider, CONTEXT, q(where=query_where), attributes=binding,
                                                   people_and_companies=True)
        return {r["record_id"] for r in result.rows}, dict(result.unknown), result.total, provider.row_reads

    pruned = await run(where)
    unpruned = await run([{"not": {"not": where[0]}}])
    assert pruned[:3] == unpruned[:3]
    assert pruned[1] == {}
    assert (await run([{"field": SEVERITY, "missing": True}]))[1] == {SEVERITY: 2}


_MANY = [f"{JIRA}/customfield_1006{i}" for i in range(6)]


@pytest.mark.parametrize("where", [
    [{"field": k, "missing": False} for k in _MANY],
    [{"field": k, "in": ["High"]} for k in _MANY],
    [{"any_of": [{"field": k, "in": ["High"]} for k in _MANY]}],
])
async def test_the_scan_prune_and_the_evaluator_agree_past_the_readings_cap(
        readable: set[str], where: list[dict[str, Any]]) -> None:
    """More undecided keys than settle enumerates readings for: each pruned condition is still a miss under both readings
    of its own key, so the empty tickets are exact misses under a double negation as well as in the pruned scan."""
    readable.update({"r001", "r002", "r003"})
    bug_only = (ApplicabilityContext(connector=JIRA, record_type="10004"),)
    definitions = {k: _definition(k, f"Field {i}", AttributeType.KEYWORD, applicability=bug_only)
                   for i, k in enumerate(_MANY)}
    binding = attr.AttributeBinding(definitions, frozenset(_MANY))

    async def run(query_where: list[dict[str, Any]]) -> tuple[set[str], dict[str, int], int | None]:
        provider = FakeProvider([_row(1, dict.fromkeys(_MANY, "High")), _row(2, None), _row(3, None)])
        with use_clock(NOW):
            result = await engine.run_record_query(provider, CONTEXT, q(where=query_where), attributes=binding,
                                                   people_and_companies=True)
        return {r["record_id"] for r in result.rows}, dict(result.unknown), result.total

    pruned = await run(where)
    unpruned = await run([{"not": {"not": c}} for c in where])
    assert pruned == unpruned
    assert pruned[1] == {}


def test_a_stale_chunk_stays_unknown_where_the_keys_contexts_cannot_decide() -> None:
    """Holding no value of a key whose context names an issue type the row does not carry, a record read in a chunk
    older than its last change may hold one now: unknown for every condition, never undecided, which would make a value
    condition an exact miss. Read at its current version it is undecided."""
    bug_only = _definition(SEVERITY, "Severity", AttributeType.KEYWORD,
                           applicability=(ApplicabilityContext(connector=JIRA, record_type="10004"),))
    binding = attr.AttributeBinding({SEVERITY: bug_only}, frozenset({SEVERITY}))
    stale = attr.resolve_row(_row(1, {POINTS: 3}, claims_mode=True, read_at=50), binding)
    current = attr.resolve_row(_row(2, {POINTS: 3}, claims_mode=True), binding)
    assert (attr.undecided(stale), stale[attr.UNKNOWN]) == ((), [SEVERITY])
    assert (attr.undecided(current), current[attr.UNKNOWN]) == ((SEVERITY,), [SEVERITY])
    found = tally(q(where=[{"field": SEVERITY, "in": ["High"]}]), [stale, current])
    assert ([r["_key"] for r in found.matched], dict(found.unknown)) == ([], {SEVERITY: 1})


def test_a_stale_chunk_stays_unknown_where_the_keys_contexts_rule_the_record_out() -> None:
    """A context naming another record group rules out a record holding no value, but only a value read now can say it
    holds none: read in a chunk older than its last change, or never read, the record is unknown, as a stored value
    decides over every context. Read at its current version it is outside the key."""
    elsewhere = _definition(SEVERITY, "Severity", AttributeType.KEYWORD,
                            applicability=(ApplicabilityContext(connector=JIRA, record_group="other"),))
    binding = attr.AttributeBinding({SEVERITY: elsewhere}, frozenset({SEVERITY}))
    stale = attr.resolve_row(_row(1, {POINTS: 3}, claims_mode=True, read_at=50), binding)
    never_read = _row(2, {POINTS: 3}, claims_mode=True)
    never_read["valuesAsOf"] = None
    unread = attr.resolve_row(never_read, binding)
    current = attr.resolve_row(_row(3, {POINTS: 3}, claims_mode=True), binding)
    for row in (stale, unread):
        assert (row[attr.UNKNOWN], row[attr.NOT_APPLICABLE]) == ([SEVERITY], [])
    assert (current[attr.UNKNOWN], current[attr.NOT_APPLICABLE]) == ([], [SEVERITY])
    for where in ([{"field": SEVERITY, "in": ["High"]}], [{"field": SEVERITY, "missing": True}]):
        found = tally(q(where=where), [stale, unread, current])
        assert ([r["_key"] for r in found.matched], dict(found.unknown)) == ([], {SEVERITY: 2}), where


_OTHER_KEY = f"{JIRA}/customfield_10099"


@pytest.mark.parametrize("sibling", [
    {"field": "priority", "in": ["LOW"]},  # a plain miss: the ticket is HIGH
    {"field": _OTHER_KEY, "in": ["x"]},  # a key whose context the row cannot decide
])
def test_a_negated_all_of_with_a_part_on_a_key_the_record_is_outside_of_leaves_it_out(sibling: dict[str, Any]) -> None:
    """A ticket filed outside Severity's record group is in no condition on Severity, negated or not: an all_of with a
    part on it is outside whatever its other parts say, so its negation does not match it either."""
    elsewhere = _definition(SEVERITY, "Severity", AttributeType.KEYWORD,
                            applicability=(ApplicabilityContext(connector=JIRA, record_group="other"),))
    bug_only = _definition(_OTHER_KEY, "Other", AttributeType.KEYWORD,
                           applicability=(ApplicabilityContext(connector=JIRA, record_type="10004"),))
    binding = attr.AttributeBinding({SEVERITY: elsewhere, _OTHER_KEY: bug_only}, frozenset({SEVERITY, _OTHER_KEY}))
    ticket = attr.resolve_row(_row(1, {POINTS: 3}, claims_mode=True), binding)
    assert attr.not_applicable(ticket, SEVERITY)
    found = tally(q(where=[{"not": {"all_of": [{"field": SEVERITY, "in": ["Web"]}, sibling]}}]), [ticket])
    assert ([r["_key"] for r in found.matched], dict(found.unknown)) == ([], {})


def test_a_negated_all_of_stays_unknown_for_an_undecided_key_a_false_sibling_hides() -> None:
    """not(all_of(Other in [x], priority in [LOW])) on a HIGH ticket holding no value of a key whose context it cannot
    judge: lacking the key, the all_of is false and its negation a match; the key not applying, the all_of is outside
    and the ticket left out. The readings differ, so the ticket is unknown for the key, as not(Other in [x]) is."""
    bug_only = _definition(_OTHER_KEY, "Other", AttributeType.KEYWORD,
                           applicability=(ApplicabilityContext(connector=JIRA, record_type="10004"),))
    binding = attr.AttributeBinding({_OTHER_KEY: bug_only}, frozenset({_OTHER_KEY}))
    ticket = attr.resolve_row(_row(1, {POINTS: 3}, claims_mode=True), binding)
    assert attr.undecided(ticket) == (_OTHER_KEY,)
    for where in ([{"not": {"all_of": [{"field": _OTHER_KEY, "in": ["x"]}, {"field": "priority", "in": ["LOW"]}]}}],
                  [{"not": {"field": _OTHER_KEY, "in": ["x"]}}]):
        found = tally(q(where=where), [ticket])
        assert ([r["_key"] for r in found.matched], dict(found.unknown)) == ([], {_OTHER_KEY: 1}), where


_FIVE = [f"{JIRA}/customfield_1007{i}" for i in range(5)]


@pytest.mark.parametrize("named", [4, 5])
@pytest.mark.parametrize(("joined", "sibling", "matched"), [
    ("any_of", {"field": "priority", "in": ["HIGH"]}, ["r001"]),  # a true sibling: a match under every reading
    ("all_of", {"field": "priority", "in": ["LOW"]}, []),  # a false sibling: a miss under every reading
])
def test_a_sibling_that_decides_every_reading_decides_past_the_readings_cap(
        named: int, joined: str, sibling: dict[str, Any], matched: list[str]) -> None:
    """A HIGH ticket holding no value of keys whose issue-type contexts it cannot judge: a sibling that decides the
    any_of or the all_of whatever those keys read decides it with five keys as with four, and nothing is unknown."""
    bug_only = (ApplicabilityContext(connector=JIRA, record_type="10004"),)
    keys = _FIVE[:named]
    binding = attr.AttributeBinding(
        {k: _definition(k, f"Field {i}", AttributeType.KEYWORD, applicability=bug_only) for i, k in enumerate(keys)},
        frozenset(keys))
    ticket = attr.resolve_row(_row(1, {POINTS: 3}, claims_mode=True), binding)
    assert attr.undecided(ticket) == tuple(keys)
    where = [{joined: [*({"field": k, "in": ["x"]} for k in keys), sibling]}]
    found = tally(q(where=where), [ticket])
    assert ([r["_key"] for r in found.matched], dict(found.unknown)) == (matched, {})


def _random_tree(rng: random.Random, keys: list[str], *, repeat: bool) -> dict[str, Any]:
    """A condition over ``keys`` (each named once, or some twice with ``repeat``) and a priority or two, in any_of,
    all_of and not, nested."""
    def key_leaf(k: str) -> dict[str, Any]:
        return rng.choice([{"field": k, "in": ["x"]}, {"field": k, "missing": True}, {"field": k, "missing": False}])
    leaves = [key_leaf(k) for k in keys] + [key_leaf(rng.choice(keys)) for _ in range(rng.randint(1, 2) if repeat else 0)]
    leaves += [{"field": "priority", "in": [rng.choice(["HIGH", "LOW"])]} for _ in range(rng.randint(0, 2))]
    rng.shuffle(leaves)

    def build(parts: list[dict[str, Any]]) -> dict[str, Any]:
        if len(parts) == 1:
            node = parts[0]
        else:
            cut = sorted(rng.sample(range(1, len(parts)), min(len(parts) - 1, rng.randint(1, 2))))
            groups = [parts[a:b] for a, b in zip([0, *cut], [*cut, len(parts)], strict=True)]
            node = {rng.choice(["any_of", "all_of"]): [build(g) for g in groups]}
        return {"not": node} if rng.random() < 0.3 else node
    return build(leaves)


@pytest.mark.parametrize("named", [4, 5])
@pytest.mark.parametrize("repeat", [False, True])
def test_settle_agrees_with_every_joint_reading_of_the_undecided_keys(named: int, repeat: bool) -> None:
    """Over generated conditions: settle's answer is the one every joint reading of the undecided keys gives, and
    unknown only where they differ. With each key named once this holds exactly past the cap too; with a key named
    twice past the cap, settle may stay unknown where the readings agree, but never answers otherwise."""
    bug_only = (ApplicabilityContext(connector=JIRA, record_type="10004"),)
    keys = _FIVE[:named]
    binding = attr.AttributeBinding(
        {k: _definition(k, f"Field {i}", AttributeType.KEYWORD, applicability=bug_only) for i, k in enumerate(keys)},
        frozenset(keys))
    ticket = attr.resolve_row(_row(1, {POINTS: 3}, claims_mode=True), binding)
    rng = random.Random(f"{named}-{repeat}")
    for _ in range(300):
        tree = _random_tree(rng, keys, repeat=repeat)
        conditions = list(q(where=[tree]).where)
        every = {_settle_carried(conditions, attr.read_as(ticket, [k for i, k in enumerate(keys) if m >> i & 1],
                                                          [k for i, k in enumerate(keys) if not m >> i & 1])).value
                 for m in range(1 << named)}
        exact = every.pop() if len(every) == 1 else None
        got = settle(conditions, ticket).value
        if repeat and named > 4:
            assert got in (None, exact), tree
        else:
            assert got == exact, tree
