"""A key's stored applicability contexts (``AttributeDefinition.applicability``) in the record query, on hand-built
definitions (no writer stores them yet):

- a stored value decides: a record holding one is judged by it, whatever its contexts say;
- the contexts only narrow inside the floor (``attribute_key_scope``): they never bring in another connector's record
  or a type the connector writes no values on;
- three-valued: a context that rules the record out leaves it out of every condition on the key, negated or not, and
  counted as not applicable; one naming a dimension the row does not carry leaves a record with no value unknown
  where lacking the key and the key not applying would answer apart, and an exact miss where both leave it out;
- a key that is not answering (its values or contexts not read whole) is unknown on every record inside the floor;
- judged from the bound definition and the row alone, with at most ``MAX_APPLICABILITY_CONTEXTS`` contexts;
- ``describe`` names no record group, readable or not.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.modules.attributes.definition import (
    MAX_APPLICABILITY_CONTEXTS,
    ApplicabilityContext,
    AttributeDefinition,
    AttributeType,
    InvalidAttribute,
)
from app.modules.attributes.rows import (
    CatalogRowError,
    definition_from_row,
    definition_to_row,
)
from app.modules.record_index.catalog import AttributeMatch
from app.modules.record_index.lookup import _match_line
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import (
    NO_VALUE,
    NOT_KEPT,
    tally,
    without_group,
)
from app.modules.retrieval.record_query.model import RecordQuery

APP = "jira-app"
KEY = f"{APP}/customfield_10001"
GROUP_A, GROUP_B, HIDDEN = "group-proj-a", "group-proj-b", "group-proj-hidden"


def _def(*contexts: ApplicabilityContext) -> AttributeDefinition:
    return AttributeDefinition(key=KEY, label="Team", type=AttributeType.KEYWORD, connector_name="JIRA",
                               connector_id=APP, applicability=contexts)


def _row(name: str, *, group: str | None, value: str | None = None, record_type: str = "TICKET",
         connector_id: str = APP, connector_name: str = "JIRA") -> dict[str, Any]:
    return {"_key": name, "recordName": name, "recordType": record_type, "connectorName": connector_name,
            "connectorId": connector_id, "recordGroupId": group,
            "sourceAttributes": json.dumps({KEY: value}) if value is not None else None,
            "people": [], "organizations": [], "links": []}


def _resolved(rows: list[dict[str, Any]], d: AttributeDefinition, *, answered: bool = True) -> list[dict[str, Any]]:
    binding = attr.AttributeBinding({KEY: d}, frozenset({KEY}) if answered else frozenset())
    return [attr.resolve_row(dict(r), binding) for r in rows]


def _ask(where: list[dict[str, Any]], rows: list[dict[str, Any]], d: AttributeDefinition, *, answered: bool = True):  # noqa: ANN202
    found = tally(RecordQuery.model_validate({"where": where}), _resolved(rows, d, answered=answered))
    return {r["_key"] for r in found.matched}, dict(found.unknown), dict(found.never_carried)


ONLY_A = _def(ApplicabilityContext(record_group=GROUP_A))
WORLD = [_row("a-set", group=GROUP_A, value="Web"), _row("a-empty", group=GROUP_A),
         _row("b-empty", group=GROUP_B), _row("b-set", group=GROUP_B, value="Core")]


def test_a_record_the_contexts_rule_out_is_left_out_of_missing_and_its_negation_and_counted() -> None:
    assert _ask([{"field": KEY, "missing": True}], WORLD, ONLY_A) == ({"a-empty"}, {}, {KEY: 1})
    assert _ask([{"field": KEY, "missing": False}], WORLD, ONLY_A) == ({"a-set", "b-set"}, {}, {KEY: 1})
    assert _ask([{"not": {"field": KEY, "missing": True}}], WORLD, ONLY_A) == ({"a-set", "b-set"}, {}, {KEY: 1})
    assert _ask([{"not": {"field": KEY, "in": ["Web"]}}], WORLD, ONLY_A) == ({"a-empty", "b-set"}, {}, {KEY: 1})


def test_without_contexts_the_same_records_are_judged_as_before() -> None:
    plain = _def()
    assert _ask([{"field": KEY, "missing": True}], WORLD, plain) == ({"a-empty", "b-empty"}, {}, {})


def test_a_stored_value_decides_whatever_the_contexts_say() -> None:
    # b-set is filed where the key does not apply, yet holds a value: it matches it.
    assert _ask([{"field": KEY, "in": ["Core"]}], WORLD, ONLY_A)[0] == {"b-set"}
    (b_set,) = [r for r in _resolved(WORLD, ONLY_A) if r["_key"] == "b-set"]
    assert attr.applies(b_set, KEY) and not attr.not_applicable(b_set, KEY)


def test_a_dimension_the_row_does_not_carry_is_unknown_never_out() -> None:
    """No store's row carries the source's own type of a record yet: a context naming one cannot be judged."""
    by_type = _def(ApplicabilityContext(record_type="10001"))
    assert _ask([{"field": KEY, "missing": True}], WORLD, by_type) == (set(), {KEY: 2}, {})
    # Holding no value, neither empty ticket can hold Web, whether the key applies to it or not: an exact miss.
    assert _ask([{"field": KEY, "in": ["Web"]}], WORLD, by_type) == ({"a-set"}, {}, {})
    # Another dimension that differs still rules the context out.
    other_group = _def(ApplicabilityContext(record_group=GROUP_B, record_type="10001"))
    assert _ask([{"field": KEY, "missing": True}], WORLD, other_group) == (set(), {KEY: 1}, {KEY: 1})


def test_a_jira_issue_type_context_reads_unknown_while_the_row_carries_no_issue_type_id() -> None:
    """A Jira field context names issue types by id. No store's row carries a ticket's issue-type id yet, so a ticket
    without a value is neither out nor missing under such a context: unknown, for every condition on the key."""
    bug_only = _def(ApplicabilityContext(connector=APP, record_type="10004"))
    tickets = [r for r in _resolved(WORLD, bug_only) if r["_key"].endswith("-empty")]
    assert [r["_key"] for r in tickets] == ["a-empty", "b-empty"]
    assert all(attr.is_unknown(r, KEY) and not attr.not_applicable(r, KEY) for r in tickets)
    # Where lacking the key and the key not applying would answer apart, the tickets are unknown.
    for where in ([{"field": KEY, "missing": True}], [{"not": {"field": KEY, "in": ["Web"]}}],
                  [{"not": {"field": KEY, "missing": False}}]):
        assert _ask(where, WORLD, bug_only)[1:] == ({KEY: 2}, {}), where
    # Where both readings leave them out, they are exact misses, as the store's prune has them.
    for where in ([{"field": KEY, "missing": False}], [{"field": KEY, "in": ["Web", "Core"]}],
                  [{"any_of": [{"field": KEY, "in": ["Web"]}, {"field": KEY, "missing": False}]}]):
        assert _ask(where, WORLD, bug_only)[1:] == ({}, {}), where


def test_the_contexts_only_narrow_inside_the_floor() -> None:
    """A context naming the connector, or every group, brings in no record the floor leaves out: not another
    connector's, not a type the connector writes no values on."""
    wide = _def(ApplicabilityContext(connector=APP), ApplicabilityContext())
    rows = [*WORLD, _row("file", group=GROUP_A, record_type="FILE"),
            _row("zd", group=GROUP_A, connector_id="zd-app", connector_name="ZENDESK")]
    # The file and the Zendesk ticket are both left out.
    assert _ask([{"field": KEY, "missing": True}], rows, wide) == ({"a-empty", "b-empty"}, {}, {KEY: 2})
    (zd,) = [r for r in _resolved(rows, wide) if r["_key"] == "zd"]
    assert not attr.applies(zd, KEY) and attr.not_applicable(zd, KEY)


def test_a_key_not_answering_is_unknown_inside_the_floor_never_applying_everywhere() -> None:
    """Its contexts may be the ones a read that failed left: every record they might rule out is unknown, not out."""
    rows = [*WORLD, _row("file", group=GROUP_A, record_type="FILE")]
    assert _ask([{"field": KEY, "missing": True}], rows, ONLY_A, answered=False) == (set(), {KEY: 4}, {KEY: 1})


def test_grouped_by_the_key_a_record_left_out_is_apart_from_those_without_a_value() -> None:
    query = RecordQuery.model_validate({"group_by": {"field": KEY}})
    by_why = {why: sorted(r["_key"] for r in rows) for why, rows in without_group(query, _resolved(WORLD, ONLY_A)).items()}
    assert by_why == {NO_VALUE: ["a-empty"], NOT_KEPT: ["b-empty"]}


def test_the_answer_says_how_many_records_the_key_does_not_apply_to() -> None:
    query = RecordQuery.model_validate({"where": [{"field": KEY, "missing": True}]})
    binding = attr.AttributeBinding({KEY: ONLY_A}, frozenset({KEY}))
    result = engine._result(query, _resolved(WORLD, ONLY_A), approximate=False, binding=binding)
    assert result.never_carried == {KEY: 1}
    text = op.render(query, result, attributes=binding)
    assert "Not matched, because the attribute does not apply to the record (its type, or where it is filed): " \
           "1 records for Team." in text
    assert "we do not keep" not in text


def test_the_contexts_of_one_definition_are_capped() -> None:
    many = tuple(ApplicabilityContext(record_group=f"g{i}") for i in range(MAX_APPLICABILITY_CONTEXTS + 1))
    with pytest.raises(InvalidAttribute):
        _def(*many)
    row = {**definition_to_row(_def()), "applicability": [c.to_row() for c in many]}
    with pytest.raises(CatalogRowError):
        definition_from_row(row)
    assert len(_def(*many[:MAX_APPLICABILITY_CONTEXTS]).applicability) == MAX_APPLICABILITY_CONTEXTS


def test_judging_reads_the_row_alone() -> None:
    """The subject is built from the row the store already returned: nothing else is read per record."""
    from app.modules.retrieval.attribute_key_scope import applicability_subject

    assert applicability_subject({"connectorId": APP, "recordGroupId": GROUP_A}) == ApplicabilityContext(
        connector=APP, record_group=GROUP_A)
    assert applicability_subject({"connectorId": APP}) == ApplicabilityContext(connector=APP)


@pytest.mark.parametrize("group", [GROUP_A, HIDDEN])
def test_describe_names_no_record_group_readable_or_hidden(group: str) -> None:
    d = _def(ApplicabilityContext(record_group=group))
    line = _match_line(AttributeMatch(d, 1.0), {APP: "Jira"})
    assert group not in line and "Team" in line


@pytest.mark.parametrize("readable", [True, False])
def test_a_hidden_twin_of_a_record_left_out_is_never_counted(readable: bool) -> None:
    """The same world, once with the record the key does not apply to readable and once with it not admitted (filed in
    a group the asker cannot open): only the readable one is counted as not applicable."""
    admitted = WORLD if readable else [r for r in WORLD if r["_key"] != "b-empty"]
    assert _ask([{"field": KEY, "missing": True}], admitted, ONLY_A) == ({"a-empty"}, {}, {KEY: 1} if readable else {})


# -- an unscoped question over two connectors


def _jira_and_linear() -> list[dict[str, Any]]:
    """Two Jira tickets (one with the key, one without) and two Linear tickets, which can never hold a Jira key."""
    return [_row("j-set", group=GROUP_A, value="Web"), _row("j-empty", group=GROUP_A),
            *(_row(f"lin-{i}", group="lin-team", connector_id="lin-app", connector_name="LINEAR") for i in (1, 2))]


def test_a_top_level_key_condition_reads_only_the_keys_connector() -> None:
    """A condition on the key that must hold, ``missing`` included, scans the key's connector alone; a negated one or a
    grouping reads every connector, so the evaluator has to leave the others' records out itself."""
    binding = attr.AttributeBinding({KEY: _def()}, frozenset({KEY}))
    for where in ([{"field": KEY, "missing": True}], [{"field": KEY, "missing": False}], [{"field": KEY, "in": ["Web"]}]):
        assert engine._attribute_connectors(RecordQuery.model_validate({"where": where}), binding) == {APP}
    for raw in ({"where": [{"not": {"field": KEY, "in": ["Web"]}}]}, {"where": [{"not": {"field": KEY, "missing": True}}]},
                {"group_by": {"field": KEY}}):
        assert engine._attribute_connectors(RecordQuery.model_validate(raw), binding) is None


@pytest.mark.parametrize("where", [[{"not": {"field": KEY, "in": ["Web"]}}], [{"not": {"field": KEY, "missing": True}}],
                                   [{"not": {"field": KEY, "missing": False}}], [{"field": KEY, "missing": True}]])
def test_another_connectors_record_is_in_neither_a_key_condition_nor_its_negation(where: list[dict[str, Any]]) -> None:
    matched, unknown, left_out = _ask(where, _jira_and_linear(), _def())
    assert not {"lin-1", "lin-2"} & matched
    assert unknown == {} and left_out == {KEY: 2}


def test_another_connectors_record_is_counted_as_not_applicable_never_as_lacking_the_key() -> None:
    found = tally(RecordQuery.model_validate({"where": [{"field": KEY, "in": ["Web"]}]}),
                  _resolved(_jira_and_linear(), _def()))
    assert {r["_key"] for r in found.matched} == {"j-set"}
    assert dict(found.lacking) == {KEY: 1} and dict(found.never_carried) == {KEY: 2}


def test_grouped_by_a_key_another_connectors_record_does_not_apply() -> None:
    query = RecordQuery.model_validate({"group_by": {"field": KEY}})
    by_why = {why: sorted(r["_key"] for r in rows)
              for why, rows in without_group(query, _resolved(_jira_and_linear(), _def())).items()}
    assert by_why == {NO_VALUE: ["j-empty"], NOT_KEPT: ["lin-1", "lin-2"]}


def test_the_keys_whose_condition_prunes_are_the_ones_the_answer_cannot_count() -> None:
    from app.modules.retrieval.record_query.pushdown import pruned_keys, pushdown

    binding = attr.AttributeBinding({KEY: _def()}, frozenset({KEY}))
    for where in ([{"field": KEY, "in": ["Web"]}], [{"field": KEY, "missing": False}]):
        assert pruned_keys(pushdown(RecordQuery.model_validate({"where": where}), binding)) == [KEY]
    for where in ([{"field": KEY, "missing": True}], [{"not": {"field": KEY, "in": ["Web"]}}]):
        assert pruned_keys(pushdown(RecordQuery.model_validate({"where": where}), binding)) == []

