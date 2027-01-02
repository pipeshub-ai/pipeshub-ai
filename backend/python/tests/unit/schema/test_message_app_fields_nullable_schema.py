"""``writerKind``, ``appIds`` and ``appNames`` on a message node may be null (not known), accepted on every store before any
build writes a null, so a rolled-back build still accepts a message node that a newer build cleared them on."""
from __future__ import annotations

import copy

import pytest
from jsonschema import Draft4Validator

from app.config.constants.arangodb import CollectionNames
from app.schema.arango.documents import (
    MESSAGE_APPS_STORED_MAX,
    MESSAGE_SCHEMA_GENERATION,
    message_record_schema,
)
from app.schema.node_validator import NodeSchemaValidator, SchemaValidationError

MESSAGES = CollectionNames.MESSAGES.value
FIELDS = ("writerKind", "appIds", "appNames")
# ArangoDB checks the rule itself with a draft-4 validator; Neo4j and PostgreSQL share the node validator.
ARANGO = Draft4Validator(message_record_schema["rule"])
NODE = NodeSchemaValidator()


def _message(**extra: object) -> dict:
    return {"_key": "msg-1", "orgId": "org-1", **extra}


def _arango(doc: dict) -> dict:
    # ArangoDB leaves system attributes out of schema validation, and the message rule does not declare _key.
    return {k: v for k, v in doc.items() if not k.startswith("_")}


def _node(doc: dict) -> dict:
    node = copy.deepcopy(doc)
    node["id"] = node.pop("_key")
    return node


def _accepted(doc: dict) -> None:
    ARANGO.validate(_arango(doc))
    NODE.validate_node(MESSAGES, _node(doc))


def _refused(doc: dict, field: str) -> None:
    errors = list(ARANGO.iter_errors(_arango(doc)))
    assert errors, "the ArangoDB rule accepted it"
    assert {e.absolute_path[0] for e in errors} == {field}, [e.message for e in errors]
    with pytest.raises(SchemaValidationError) as refused:
        NODE.validate_node(MESSAGES, _node(doc))
    assert refused.value.original_error.absolute_path[0] == field, str(refused.value)


def test_the_rule_is_generation_3() -> None:
    assert MESSAGE_SCHEMA_GENERATION >= 3


@pytest.mark.parametrize("doc", [
    pytest.param(_message(), id="absent"),
    pytest.param(_message(writerKind=None, appIds=None, appNames=None), id="all-null"),
    pytest.param(_message(writerKind="APP", appIds=["A1"], appNames=["Bot"]), id="app"),
    pytest.param(_message(writerKind="HUMAN", appIds=[], appNames=[]), id="human"),
    pytest.param(_message(writerKind="MIXED", appIds=None, appNames=None), id="mixed-apps-unknown"),
])
def test_a_message_with_known_or_unknown_app_fields_validates_on_every_store(doc: dict) -> None:
    _accepted(doc)


def test_a_partial_update_clearing_the_app_fields_validates() -> None:
    NODE.validate_node_update(MESSAGES, dict.fromkeys(FIELDS))


@pytest.mark.parametrize("field,doc", [
    pytest.param("writerKind", _message(writerKind="BOT"), id="unknown-kind"),
    pytest.param("writerKind", _message(writerKind=""), id="empty-kind"),
    pytest.param("appIds", _message(appIds=[""]), id="empty-app-id"),
    pytest.param("appIds", _message(appIds=[None]), id="null-app-id"),
    pytest.param("appNames", _message(appNames=[None]), id="null-app-name"),
    pytest.param("appIds", _message(appIds="A1"), id="ids-not-a-list"),
    pytest.param("appIds", _message(appIds=["A"] * (MESSAGE_APPS_STORED_MAX + 1)), id="ids-over-the-bound"),
    pytest.param("appNames", _message(appNames=["n"] * (MESSAGE_APPS_STORED_MAX + 1)), id="names-over-the-bound"),
])
def test_a_value_that_is_neither_null_nor_the_shape_is_still_refused_on_every_store(field: str, doc: dict) -> None:
    _refused(doc, field)
