"""Building a record's index document (``app.modules.record_index.document``)."""

from __future__ import annotations

import pytest

from app.modules.attributes.claims import Unreadable, unreadable
from app.modules.attributes.definition import Cardinality
from app.modules.record_index.catalog import (
    AttributeCatalog,
    AttributeDefinition,
    AttributeType,
    Visibility,
)
from app.modules.record_index.document import (
    MAX_VALUES_PER_ATTRIBUTE,
    BuildNotes,
    build_document,
    epoch_ms,
)
from app.services.vector_db.record_index import RECORD_INDEX_SCHEMA_VERSION

ACCESS = {"connectorIds": ["jira-1"], "recordGroupIds": ["g1"], "rootRecordGroupIds": [], "scopeStamp": "container"}
JAN_2 = 1767312000000  # 2026-01-02T00:00:00Z


def _row(**over: object) -> dict:
    row = {"_key": "r1", "recordType": "TICKET", "connectorName": "JIRA", "connectorId": "jira-1", "recordGroupId": "g1",
           "createdAt": JAN_2, "updatedAt": JAN_2 + 86_400_000, "version": 3,
           "ticket": {"status": "in_progress", "sourceStatus": "In Review", "priority": "High", "resolvedAt": None,
                      "dueAt": None},
           "deal": None}
    row.update(over)
    return row


def _catalog(*defs: AttributeDefinition) -> AttributeCatalog:
    c = AttributeCatalog("org")
    c.add(defs)
    return c


def _attr(field_id: str, label: str, t: AttributeType, **kw: object) -> AttributeDefinition:
    return AttributeDefinition(key=f"jira-1/{field_id}", label=label, type=t, connector_name="JIRA", connector_id="jira-1", **kw)


def test_core_fields_are_typed_and_cased_once() -> None:
    doc = build_document(_row(), org_id="org", record_version=3, access=ACCESS)
    assert "status=IN_PROGRESS" in doc.attr_kw and "priority=HIGH" in doc.attr_kw
    assert "source_status=in review" in doc.attr_kw
    assert "source=JIRA" in doc.attr_kw and "record_type=TICKET" in doc.attr_kw
    assert {"k": "created", "v": JAN_2} in doc.attr_date
    assert not any(e["k"] == "resolved" for e in doc.attr_date)
    assert not any(t.startswith("container=") for t in doc.attr_kw)


def test_derived_deal_fields_come_from_the_deal() -> None:
    doc = build_document(_row(recordType="DEAL", ticket=None,
                              deal={"amount": 52000, "closeDate": "2026-03-31", "isWon": True, "isClosed": True}),
                         org_id="org", record_version=1, access=ACCESS)
    assert "deal_outcome=WON" in doc.attr_kw
    assert {"k": "amount", "v": 52000.0} in doc.attr_num
    assert any(e["k"] == "close_date" for e in doc.attr_date)


def test_catalog_attributes_are_written_by_type_and_unknown_or_restricted_ones_are_not() -> None:
    catalog = _catalog(_attr("c_pts", "Story points", AttributeType.NUMBER),
                       _attr("c_date", "Go-live", AttributeType.DATE),
                       _attr("c_tags", "Teams", AttributeType.KEYWORD, cardinality=Cardinality.MANY),
                       _attr("c_secret", "Margin", AttributeType.NUMBER, visibility=Visibility.RESTRICTED))
    notes = BuildNotes()
    doc = build_document(_row(), org_id="org", record_version=3, access=ACCESS, catalog=catalog, notes=notes,
                         source_attributes={"jira-1/c_pts": 5, "jira-1/c_date": "2026-01-02", "jira-1/c_tags": ["Core", "Web"],
                                            "jira-1/c_secret": 0.4, "jira-1/gone": "x", "jira-1/c_pts_bad": None})
    assert {"k": "jira-1/c_pts", "v": 5.0} in doc.attr_num
    assert {"k": "jira-1/c_date", "v": JAN_2} in doc.attr_date
    assert {"jira-1/c_tags=Core", "jira-1/c_tags=Web"} <= set(doc.attr_kw)
    assert not any("c_secret" in str(x) for x in [*doc.attr_kw, *doc.attr_num])
    assert notes.restricted_skipped == 1 and notes.unknown_attributes == 2


def test_an_unreadable_value_is_counted_not_guessed() -> None:
    notes = BuildNotes()
    doc = build_document(_row(), org_id="org", record_version=1, access=ACCESS, notes=notes,
                         catalog=_catalog(_attr("c_pts", "Story points", AttributeType.NUMBER)),
                         source_attributes={"jira-1/c_pts": "lots"})
    assert not any(e["k"] == "jira-1/c_pts" for e in doc.attr_num)
    assert notes.unreadable_values == 1


def test_a_value_too_large_for_a_float_is_counted_unreadable_not_raised() -> None:
    notes = BuildNotes()
    doc = build_document(_row(), org_id="org", record_version=1, access=ACCESS, notes=notes,
                         catalog=_catalog(_attr("c_pts", "Story points", AttributeType.NUMBER),
                                          _attr("c_date", "Go-live", AttributeType.DATE)),
                         source_attributes={"jira-1/c_pts": 10**400, "jira-1/c_date": 10**400})
    assert not any(e["k"].startswith("jira-1/") for e in [*doc.attr_num, *doc.attr_date])
    assert notes.unreadable_values == 2


def _many(field_id: str, t: AttributeType) -> AttributeDefinition:
    return _attr(field_id, field_id, t, cardinality=Cardinality.MANY)


@pytest.mark.parametrize(("definition", "raw"), [
    (_many("c_tags", AttributeType.KEYWORD), [f"v{i}" for i in range(MAX_VALUES_PER_ATTRIBUTE + 7)]),
    (_many("c_pts", AttributeType.NUMBER), [3, "lots", 5]),
    (_many("c_tags", AttributeType.KEYWORD), unreadable(Unreadable.CUT)),
    (_attr("c_pts", "Story points", AttributeType.NUMBER), unreadable(Unreadable.READ_FAILED)),
    (_attr("c_tags", "Team", AttributeType.KEYWORD), ["Core", "Web"]),
], ids=["past-the-bound", "an-item-not-of-the-type", "marker-list", "marker-single", "list-on-a-single-key"])
def test_a_catalog_value_not_read_whole_writes_no_term_and_is_counted(definition: AttributeDefinition, raw: object) -> None:
    """As the projector's resolution reads it: unknown, so no part of it is indexed as the whole, nor cut to the bound."""
    notes = BuildNotes()
    doc = build_document(_row(), org_id="org", record_version=1, access=ACCESS, notes=notes,
                         catalog=_catalog(definition), source_attributes={definition.key: raw})
    terms = [*doc.attr_kw, *(e["k"] for e in [*doc.attr_num, *doc.attr_date])]
    assert not any(t.startswith(definition.key) for t in terms), terms
    assert (notes.values_not_whole, notes.values_cut, notes.unreadable_values) == (1, 0, 0)


def test_a_whole_list_within_the_bound_and_one_holding_only_empty_items_are_values() -> None:
    notes = BuildNotes()
    values = [f"v{i}" for i in range(MAX_VALUES_PER_ATTRIBUTE - 2)]
    doc = build_document(_row(), org_id="org", record_version=1, access=ACCESS, notes=notes,
                         catalog=_catalog(_many("c_tags", AttributeType.KEYWORD), _many("c_none", AttributeType.KEYWORD)),
                         source_attributes={"jira-1/c_tags": [*values, None, " "], "jira-1/c_none": [None, ""]})
    assert sum(t.startswith("jira-1/c_tags=") for t in doc.attr_kw) == MAX_VALUES_PER_ATTRIBUTE - 2
    assert not any(t.startswith("jira-1/c_none=") for t in doc.attr_kw)
    assert (notes.values_not_whole, notes.values_cut) == (0, 0)


def test_the_payload_carries_identity_version_and_access() -> None:
    payload = build_document(_row(), org_id="org", record_version=3, access=ACCESS).to_payload()
    assert payload["orgId"] == "org" and payload["recordId"] == "r1" and payload["recordVersion"] == 3
    assert payload["schemaVersion"] == RECORD_INDEX_SCHEMA_VERSION
    assert payload["connectorIds"] == ["jira-1"] and payload["scopeStamp"] == "container"


def test_dates_read_from_iso_text_or_epoch_ms() -> None:
    assert epoch_ms("2026-01-02") == JAN_2
    assert epoch_ms("2026-01-02T00:00:00Z") == JAN_2
    assert epoch_ms("2026-01-02T05:30:00+05:30") == JAN_2
    assert epoch_ms(JAN_2) == JAN_2
    assert epoch_ms("soon") is None and epoch_ms(True) is None and epoch_ms(float("nan")) is None


def test_a_record_with_a_parent_builds_and_its_parent_is_not_indexed() -> None:
    # The parent is kept only once the asker's access check admits it, so the index never carries it.
    doc = build_document(_row(parentIds=["epic-1"], parent="epic-1"), org_id="org", record_version=1, access=ACCESS)
    assert not any("epic-1" in t for t in doc.attr_kw)
