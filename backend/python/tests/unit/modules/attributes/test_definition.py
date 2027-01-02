"""The one attribute definition: 1.0 callers unchanged, the new fields, stored rows and the record-metadata adapter."""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.models.record_metadata import (
    MetadataProvenance,
    MetadataSchema,
    PropertyDefinition,
    PropertyType,
)
from app.modules.attributes import adapters
from app.modules.attributes.core_keys import CORE_KEYS, is_core_key
from app.modules.attributes.definition import (
    ApplicabilityContext,
    Applies,
    AttributeDefinition,
    AttributeType,
    Capabilities,
    Cardinality,
    ClaimMethod,
    DefinitionOrigin,
    InvalidAttribute,
    ValueClass,
    Visibility,
)
from app.modules.attributes.rows import (
    CatalogRowError,
    definition_from_row,
    definition_to_row,
)
from app.modules.record_index import catalog as v1


def _d(**kw: object) -> AttributeDefinition:
    base: dict = {"key": "jira-1/customfield_1", "label": "Story points", "type": AttributeType.NUMBER,
                  "connector_name": "JIRA", "connector_id": "jira-1"}
    base.update(kw)
    return AttributeDefinition(**base)


def test_the_record_index_names_are_the_one_definition() -> None:
    assert v1.AttributeDefinition is AttributeDefinition
    assert v1.AttributeType is AttributeType and v1.Visibility is Visibility
    positional = AttributeDefinition("jira-1/c", "C", AttributeType.KEYWORD, "JIRA", "jira-1", "connector", "d",
                                     Visibility.RECORD, ("alias",))
    assert positional.aliases == ("alias",) and positional.origin_kind is DefinitionOrigin.CONNECTOR


@pytest.mark.parametrize(("origin", "kind", "name"), [
    ("connector", DefinitionOrigin.CONNECTOR, ""), ("pack:pdlc", DefinitionOrigin.PACK, "pdlc"),
    ("discovered", DefinitionOrigin.DISCOVERED, ""), ("discovered:deadline@3", DefinitionOrigin.DISCOVERED, "deadline@3"),
])
def test_origins(origin: str, kind: DefinitionOrigin, name: str) -> None:
    d = _d(origin=origin)
    assert (d.origin_kind, d.origin_name) == (kind, name)


@pytest.mark.parametrize(("kw", "reason"), [
    ({"origin": "user"}, "origin"),
    ({"origin": "pack:"}, "names no pack"),
    ({"origin": "org"}, "scoped '@org'"),
    ({"enum_values": (("1", "One"),)}, "enum attributes only"),
    ({"type": AttributeType.ENUM, "enum_values": (("1", "A"), ("1", "B"))}, "repeats"),
    ({"claim_methods": (ClaimMethod.CONNECTOR, ClaimMethod.CORRECTION)}, "extracted key"),
    ({"claim_methods": ()}, "empty"),
    ({"key": "jira-2/x"}, "not scoped"),
])
def test_an_inconsistent_definition_is_refused(kw: dict, reason: str) -> None:
    with pytest.raises(InvalidAttribute, match=reason):
        _d(**kw)


def test_type_defaults_and_fail_closed() -> None:
    assert _d(type=AttributeType.TEXT).effective_capabilities.filterable is False
    assert _d(type=AttributeType.ENUM, enum_values=(("10042", "Gold"),)).effective_value_class is ValueClass.CLOSED
    assert _d(type=AttributeType.ENUM, enum_values=(("10042", "Gold"),)).enum_label("10042") == "Gold"
    assert _d().effective_value_class is ValueClass.FREE
    assert _d(row_only=True).fails_closed and _d(visibility=Visibility.RESTRICTED).fails_closed
    assert not _d().fails_closed
    with pytest.raises(InvalidAttribute):
        Capabilities(facetable=True, filterable=False)


def test_applicability_is_a_conjunction_and_empty_means_everywhere() -> None:
    d = _d(applicability=(ApplicabilityContext(record_group="PROJ"), ApplicabilityContext(record_type="Bug", form="f1")))
    assert d.applies_to(ApplicabilityContext(connector="jira-1", record_group="PROJ")) is Applies.IN
    assert d.applies_to(ApplicabilityContext(record_type="Bug", form="f1", record_group="OTHER")) is Applies.IN
    assert d.applies_to(ApplicabilityContext(record_type="Task", form="f1", record_group="OTHER")) is Applies.OUT
    assert _d().applies_to(ApplicabilityContext(record_group="ANY")) is Applies.IN


def test_a_dimension_the_subject_lacks_is_unknown_never_out() -> None:
    """A context naming a form, against a subject whose form is not known, can show the field neither to apply nor not
    to: unknown. A dimension that differs still rules it out, whatever else is unknown."""
    bug_form = ApplicabilityContext(record_type="Bug", form="f1")
    assert bug_form.matches(ApplicabilityContext(record_type="Bug")) is Applies.UNKNOWN
    assert bug_form.matches(ApplicabilityContext(record_type="Task")) is Applies.OUT
    assert bug_form.matches(ApplicabilityContext(record_type="Bug", form="f1")) is Applies.IN
    d = _d(applicability=(ApplicabilityContext(record_group="PROJ"), bug_form))
    # PROJ rules the first out; the second may hold it.
    assert d.applies_to(ApplicabilityContext(record_type="Bug", record_group="OTHER")) is Applies.UNKNOWN
    assert d.applies_to(ApplicabilityContext(record_type="Bug", record_group="PROJ")) is Applies.IN
    assert d.applies_to(ApplicabilityContext()) is Applies.UNKNOWN


def test_applicability_rows_use_camel_case_keys_and_round_trip() -> None:
    every = ApplicabilityContext(connector="j-1", record_group="P", record_type="Bug", form="f", object_type="o")
    d = _d(applicability=(every, ApplicabilityContext(record_type="Task")))
    row = definition_to_row(d)
    assert row["applicability"] == [
        {"connector": "j-1", "recordGroup": "P", "recordType": "Bug", "form": "f", "objectType": "o"},
        {"recordType": "Task"},
    ]
    assert definition_from_row(row) == d


@pytest.mark.parametrize("context", [{"record_group": "P"}, {"recordGroup": "P", "issueType": "1"}, ["recordGroup"],
                                     {"recordType": ""}, {"recordType": 7}])
def test_an_applicability_row_this_release_cannot_read_is_a_load_error(context: object) -> None:
    """Read as "any", an unknown dimension would widen where the key applies."""
    with pytest.raises(CatalogRowError):
        definition_from_row({**definition_to_row(_d()), "applicability": [context]})


def test_a_shape_change_is_seen_and_a_label_change_is_not() -> None:
    assert _d().projection_shape() != _d(row_only=True).projection_shape()
    assert _d().projection_shape() == _d(label="Points", aliases=("sp",)).projection_shape()


def test_a_change_of_claim_methods_is_a_shape_change_and_their_order_is_not() -> None:
    both = _d(claim_methods=(ClaimMethod.CONNECTOR, ClaimMethod.EXTRACTED))
    assert both.projection_shape() != _d(claim_methods=(ClaimMethod.CONNECTOR,)).projection_shape()
    assert both.projection_shape() == _d(claim_methods=(ClaimMethod.EXTRACTED, ClaimMethod.CONNECTOR)).projection_shape()


def test_rows_round_trip_and_stay_small_for_plain_fields() -> None:
    plain = _d()
    assert definition_to_row(plain) == v1.definitions_to_rows([plain])[0]
    rich = _d(type=AttributeType.ENUM, enum_values=(("1", "Gold"), ("2", "Silver")), cardinality=Cardinality.MANY,
              hidden_aliases=("cf[1]",), applicability=(ApplicabilityContext(record_group="P"),), volatile=True,
              claim_methods=(ClaimMethod.CONNECTOR, ClaimMethod.EXTRACTED, ClaimMethod.CORRECTION), values_chunk=2,
              capabilities=Capabilities(facetable=True, sortable=True), unit="USD", supersedes="jira-1/old")
    assert definition_from_row(definition_to_row(rich)) == rich
    # A 1.0 reader keeps reading the 1.0 fields of a v2 row.
    assert v1.definitions_from_rows([definition_to_row(rich)])[0].key == rich.key


@pytest.mark.parametrize("row", [{"key": "a/b"}, {**definition_to_row(_d()), "type": "blob"},
                                 {**definition_to_row(_d()), "applicability": [{"nope": 1}]}, "x"])
def test_an_unreadable_row_is_a_load_error_not_a_dropped_definition(row: object) -> None:
    with pytest.raises(CatalogRowError):
        definition_from_row(row)


def test_record_metadata_properties_map_onto_the_definition() -> None:
    schema = MetadataSchema(schema_id="o:kb-1:1", properties=(
        PropertyDefinition(name="tier", type=PropertyType.ENUM, display_label="Tier", enum_values=("gold", "silver"),
                           facetable=True),
        PropertyDefinition(name="tags", type=PropertyType.STRING_LIST, display_label="Tags", filterable=True),
        PropertyDefinition(name="summary", type=PropertyType.STRING, display_label="Summary", searchable=True),
        PropertyDefinition(name="due", type=PropertyType.DATETIME, display_label="Due", semantic_label="modified_at"),
    ))
    got = {d.field_id: d for d in adapters.from_schema(schema, connector_id="kb-1", connector_name="KB")}
    assert got["tier"].type is AttributeType.ENUM and got["tier"].enum_values == (("gold", "gold"), ("silver", "silver"))
    assert got["tier"].effective_capabilities.facetable
    assert got["tags"].cardinality is Cardinality.MANY and got["tags"].type is AttributeType.KEYWORD
    assert got["summary"].type is AttributeType.TEXT
    assert got["due"].type is AttributeType.DATE and got["due"].semantic_label == "modified_at"
    assert all(d.key == f"kb-1/{name}" for name, d in got.items())
    assert adapters.CLAIM_METHOD_OF_PROVENANCE[MetadataProvenance.EXTRACTED] is ClaimMethod.EXTRACTED


def test_core_keys_are_bare_registry_keys_that_take_extraction() -> None:
    assert set(CORE_KEYS) == {"*/resolution", "*/severity", "*/started_at", "*/team", "*/environment", "*/product"}
    assert is_core_key("*/severity") and not is_core_key("*/support_desk.severity")
    assert all(ClaimMethod.EXTRACTED in d.claim_methods for d in CORE_KEYS.values())


def test_key_epoch_is_not_part_of_equality() -> None:
    assert replace(_d(), key_epoch=3) == _d()


def test_a_stored_schema_from_before_the_facet_rules_still_adapts_and_stays_as_narrow() -> None:
    prop = PropertyDefinition(name="tier", type=PropertyType.ENUM, display_label="Tier", enum_values=("gold",),
                              facetable=True, retrievable=False)
    got = adapters.from_property(prop, connector_id="kb-1", connector_name="KB")
    caps = got.effective_capabilities
    assert not caps.facetable
    assert (caps.filterable, caps.retrievable) == (prop.filterable, prop.retrievable)


@pytest.mark.parametrize(("field", "value"), [
    ("capabilities", []), ("capabilities", "filterable"), ("valuesChunk", 1.5), ("valuesChunk", "2"),
    ("valuesChunk", True), ("rowOnly", "false"), ("volatile", 1), ("history", None),
    # an empty or non-list value is malformed: only an absent or null field takes the default
    ("claimMethods", []), ("claimMethods", ""), ("claimMethods", "connector"), ("aliases", ""), ("aliases", {}),
    ("hiddenAliases", 0), ("enumValues", ""), ("applicability", {}),
])
def test_a_row_with_a_malformed_field_is_refused_not_defaulted(field: str, value: object) -> None:
    row = {**definition_to_row(_d()), field: value}
    with pytest.raises(CatalogRowError):
        definition_from_row(row)


@pytest.mark.parametrize("field", ["claimMethods", "aliases", "hiddenAliases", "enumValues", "applicability"])
def test_an_absent_or_null_list_field_takes_its_default(field: str) -> None:
    row = definition_to_row(_d())
    assert definition_from_row({k: v for k, v in row.items() if k != field}) == _d()
    assert definition_from_row({**row, field: None}) == _d()
