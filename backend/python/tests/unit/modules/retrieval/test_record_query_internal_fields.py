"""Fields only an extension's resolution names (``record_fields.INTERNAL_FIELDS``),
and the ``missing`` option of a field condition.

``iteration_id`` reads a ticket's ``iterationIds``: the external ids of its
timeboxes' ITERATION records, which tell two sprints of one name apart. The
model is never offered it, so the find_records description and every field
list it reads stay as they were."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from app.agents.actions.knowledge_graph.ops.record_query import (
    field_guide,
    value_fields,
    work_guide,
)
from app.models.entities import RecordType, TicketRecord
from app.modules.record_index.document import CORE_FIELDS
from app.modules.retrieval.record_fields import (
    FIELDS,
    INTERNAL_FIELDS,
    LIST_FIELDS,
    Store,
    field,
)
from app.modules.retrieval.record_query.evaluate import evaluate_all, field_value
from app.modules.retrieval.record_query.model import AnyOf, FieldCondition, RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.common.record_query_rows import (
    PUSHED_LIST_PROPERTIES,
    pushed_list_property,
)


def _row(ticket: dict[str, Any] | None) -> dict[str, Any]:
    return {"_key": "r", "recordName": "r", "recordType": "TICKET", "connectorName": "JIRA",
            "recordGroupId": "proj", "createdAt": 1, "updatedAt": 1, "ticket": ticket,
            "people": [], "organizations": [], "links": []}


def _cond(**kw: Any) -> FieldCondition:  # noqa: ANN401
    return FieldCondition.model_validate(kw)


def test_iteration_id_reads_the_ids_a_ticket_stores_beside_its_iteration_names() -> None:
    spec = field("iteration_id")
    assert (spec.property, spec.store, spec.multi) == ("iterationIds", Store.TICKET, True)
    stored = TicketRecord(org_id="o", record_name="t", record_type=RecordType.TICKET, external_record_id="x",
                          version=1, origin="CONNECTOR", connector_name="JIRA", connector_id="c",
                          iterations=["Sprint 12"], iteration_ids=["jira-sprint-1-7"]).to_arango_record()
    assert stored["iterationIds"] == ["jira-sprint-1-7"]
    assert field_value(_row({"iterationIds": ["jira-sprint-1-7"]}), "iteration_id") == ["jira-sprint-1-7"]


def test_the_model_is_never_offered_an_internal_field() -> None:
    assert set(INTERNAL_FIELDS) == {"iteration_id"}
    assert not set(INTERNAL_FIELDS) & (set(FIELDS) | set(LIST_FIELDS) | set(value_fields()))
    assert "iteration_id" not in field_guide() and "iteration_id" not in work_guide()
    assert "iteration_id" not in {f.name for f in CORE_FIELDS}
    with pytest.raises(ValueError) as err:
        field("no_such_field")
    assert "iteration_id" not in str(err.value)
    # Only by its exact name: no alias reaches it.
    with pytest.raises(ValueError):
        field("iteration ids")


def test_an_internal_list_field_is_pushed_and_compared_as_iterations_is() -> None:
    pushed = pushdown(RecordQuery.model_validate({"where": [
        {"field": "iteration_id", "in": ["jira-sprint-1-7"]}, {"field": "sprint", "in": ["Sprint 12"]}]}))
    assert pushed["lists"] == [{"property": "iterationIds", "values": ["JIRA-SPRINT-1-7"]},
                               {"property": "iterations", "values": ["SPRINT 12"]}]
    assert "iterationIds" in PUSHED_LIST_PROPERTIES
    assert pushed_list_property({"property": "iterationIds"}) == "iterationIds"
    row = _row({"iterations": ["Sprint 12"], "iterationIds": ["jira-sprint-1-7"]})
    assert evaluate_all([_cond(field="iteration_id", **{"in": ["JIRA-SPRINT-1-7"]})], row).value is True
    assert evaluate_all([_cond(field="iteration_id", **{"in": ["jira-sprint-1-8"]})], row).value is False



def test_the_pushed_list_properties_are_the_registrys_multi_valued_fields() -> None:
    """The names written into a query are spelled out for the query-text guard; they stay the registry's."""
    registry = {FIELDS[name].property for name in LIST_FIELDS} | {
        f.property for f in INTERNAL_FIELDS.values() if f.multi
    }
    assert registry == PUSHED_LIST_PROPERTIES


@pytest.mark.parametrize("name", [
    "", "status", "labels}) OR true //", "labels ", "LABELS", "n.labels", "`labels`",
])
def test_a_list_property_not_in_the_registry_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="not a list property"):
        pushed_list_property({"property": name, "values": ["x"]})


def test_the_property_returned_is_the_registrys_string_not_the_entrys() -> None:
    asked = "".join(["fix", "Versions"])
    got = pushed_list_property({"property": asked})
    assert got == asked
    assert any(got is known for known in PUSHED_LIST_PROPERTIES)

@pytest.mark.parametrize(("ticket", "missing"), [
    (None, True),  # no Ticket node
    ({"iterations": ["Sprint 12"]}, True),  # synced before ids were stored: no property
    ({"iterationIds": []}, True),
    ({"iterationIds": ["jira-sprint-1-7"]}, False),
])
def test_missing_holds_when_the_record_carries_no_value_and_is_never_unknown(
    ticket: dict[str, Any] | None, missing: bool,
) -> None:
    verdict = evaluate_all([_cond(field="iteration_id", missing=True)], _row(ticket))
    assert verdict.value is missing and not verdict.unknown_fields


def test_missing_works_on_a_single_value_field_too() -> None:
    assert evaluate_all([_cond(field="milestone", missing=True)], _row({"milestone": None})).value is True
    assert evaluate_all([_cond(field="milestone", missing=True)], _row({"milestone": "M1"})).value is False


@pytest.mark.parametrize("bad", [
    {"field": "iteration_id", "missing": False, "in": ["x"]},
    {"field": "iteration_id", "missing": True, "in": ["x"]},
    {"field": "created", "missing": True, "from": "2026-01-01"},
])
def test_missing_is_true_or_false_alone(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        FieldCondition.model_validate(bad)


def test_missing_is_decided_by_the_engine_never_pushed() -> None:
    query = RecordQuery.model_validate({"where": [
        {"field": "iteration_id", "missing": True}, {"field": "created", "missing": True}]})
    assert pushdown(query) == {}


def test_ids_or_names_where_no_ids_are_stored() -> None:
    """The shape a sprint root resolves to: its id where the ticket stores ids,
    its name on a ticket synced before ids were stored."""
    cond = AnyOf.model_validate({"any_of": [
        {"all_of": [{"not": {"field": "iteration_id", "missing": True}},
                    {"field": "iteration_id", "in": ["jira-sprint-1-7"]}]},
        {"all_of": [{"field": "iteration_id", "missing": True}, {"field": "iteration", "in": ["Sprint 12"]}]},
    ]})
    def holds(ticket: dict[str, Any]) -> bool | None:
        return evaluate_all([cond], _row(ticket)).value

    assert holds({"iterations": ["Sprint 12"], "iterationIds": ["jira-sprint-1-7"]}) is True
    # Same name, another board's sprint: told apart by its id.
    assert holds({"iterations": ["Sprint 12"], "iterationIds": ["jira-sprint-1-8"]}) is False
    assert holds({"iterations": ["Sprint 12"]}) is True
    assert holds({"iterations": ["Sprint 11"]}) is False
