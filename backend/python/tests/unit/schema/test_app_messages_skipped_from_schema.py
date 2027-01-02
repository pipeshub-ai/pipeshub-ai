"""``appMessagesSkippedFrom`` on an app document: an epoch-ms integer (at least 1) or null, accepted on every store before
any build writes it, so a rolled-back build still accepts an app document that a newer build wrote it on."""
from __future__ import annotations

import copy

import pytest
from jsonschema import Draft4Validator

from app.config.constants.arangodb import CollectionNames, ConnectorScopes
from app.schema.arango.documents import APP_SCHEMA_GENERATION, app_schema
from app.schema.node_validator import NodeSchemaValidator, SchemaValidationError

FIELD = "appMessagesSkippedFrom"
APPS = CollectionNames.APPS.value
# ArangoDB checks the rule itself with a draft-4 validator (the app rule declares _key, so the document keeps it);
# Neo4j and PostgreSQL share the node validator.
ARANGO = Draft4Validator(app_schema["rule"])
NODE = NodeSchemaValidator()


def _app(**extra: object) -> dict:
    return {
        "_key": "app-1",
        "name": "Slack",
        "type": "SLACK",
        "appGroup": "Slack",
        "scope": ConnectorScopes.TEAM.value,
        "isActive": True,
        "createdAtTimestamp": 1,
        "appMessagesSkipped": True,
        **extra,
    }


def _node(doc: dict) -> dict:
    node = copy.deepcopy(doc)
    node["id"] = node.pop("_key")
    return node


def test_the_field_is_an_epoch_ms_integer_or_null_of_generation_27() -> None:
    assert app_schema["rule"]["properties"][FIELD] == {"type": ["integer", "null"], "minimum": 1}
    assert APP_SCHEMA_GENERATION >= 27


@pytest.mark.parametrize("doc", [
    pytest.param(_app(), id="absent"),
    pytest.param(_app(appMessagesSkippedFrom=1_767_225_600_123), id="epoch-ms"),
    pytest.param(_app(appMessagesSkippedFrom=1), id="minimum"),
    pytest.param(_app(appMessagesSkippedFrom=None), id="null"),
])
def test_an_app_with_or_without_the_bound_validates_on_every_store(doc: dict) -> None:
    ARANGO.validate(doc)
    NODE.validate_node(APPS, _node(doc))


@pytest.mark.parametrize("value", [None, 1_767_225_600_123])
def test_a_partial_update_setting_or_clearing_the_bound_validates(value: int | None) -> None:
    NODE.validate_node_update(APPS, {"appMessagesSkipped": value is not None, FIELD: value})


@pytest.mark.parametrize("value", [
    pytest.param(0, id="zero"),
    pytest.param(-1_767_225_600_123, id="negative"),
    pytest.param(1.5, id="fraction"),
    pytest.param(2.0, id="float"),
    pytest.param("1767225600123", id="string"),
    pytest.param(True, id="boolean"),
])
def test_a_bound_that_is_not_a_positive_integer_is_refused_on_every_store(value: object) -> None:
    doc = _app(appMessagesSkippedFrom=value)
    errors = list(ARANGO.iter_errors(doc))
    assert errors, "the ArangoDB rule accepted it"
    assert {e.absolute_path[0] for e in errors} == {FIELD}, [e.message for e in errors]
    with pytest.raises(SchemaValidationError) as full:
        NODE.validate_node(APPS, _node(doc))
    assert full.value.original_error.absolute_path[0] == FIELD, str(full.value)
    with pytest.raises(SchemaValidationError) as partial:
        NODE.validate_node_update(APPS, {FIELD: value})
    assert partial.value.original_error.absolute_path[0] == FIELD, str(partial.value)
