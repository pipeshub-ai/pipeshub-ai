"""Generation 7 of the record groups rule: a chat channel's pinned messages with the time they were read.

The pair is optional, so every group an older writer sends is still accepted, and it is written and removed together:
a stored list always has a known age. ArangoDB's draft-4 and the Neo4j / PostgreSQL node validator read the rule alike.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from jsonschema import Draft4Validator

from app.config.constants.arangodb import CollectionNames
from app.models.chat_pins import (
    CHANNEL_PIN_MAX_LENGTH,
    CHANNEL_PINS_PROPERTY,
    CHANNEL_PINS_READ_AT_PROPERTY,
    CHANNEL_PINS_STORED_MAX,
)
from app.schema.arango.documents import (
    RECORD_GROUP_SCHEMA_GENERATION,
    record_group_schema,
)
from app.schema.node_validator import NodeSchemaValidator, SchemaValidationError

GROUPS = CollectionNames.RECORD_GROUPS.value
OLD_GROUP = {"groupName": "general", "groupType": "SLACK_CHANNEL", "connectorName": "SLACK WORKSPACE",
             "createdAtTimestamp": 1, "channelType": "PUBLIC"}
READ_AT = 1_767_225_600_000


def _accepted(**props: Any) -> None:  # noqa: ANN401
    NodeSchemaValidator().validate_node(GROUPS, {"id": "g1", **OLD_GROUP, **props})
    assert Draft4Validator(record_group_schema["rule"]).is_valid({**OLD_GROUP, **props})


def _refused(**props: Any) -> None:  # noqa: ANN401
    with pytest.raises(SchemaValidationError):
        NodeSchemaValidator().validate_node(GROUPS, {"id": "g1", **OLD_GROUP, **props})
    assert not Draft4Validator(record_group_schema["rule"]).is_valid({**OLD_GROUP, **props})


def test_generation_7_adds_the_pair_only() -> None:
    old = copy.deepcopy(record_group_schema["rule"])
    del old["properties"][CHANNEL_PINS_PROPERTY], old["properties"][CHANNEL_PINS_READ_AT_PROPERTY], old["anyOf"]
    assert RECORD_GROUP_SCHEMA_GENERATION == 7
    assert Draft4Validator(old).is_valid(OLD_GROUP)
    assert not Draft4Validator(old).is_valid({**OLD_GROUP, CHANNEL_PINS_PROPERTY: [], CHANNEL_PINS_READ_AT_PROPERTY: 1})


def test_an_older_writers_group_is_accepted() -> None:
    _accepted()


def test_pins_with_their_read_time_are_accepted_and_none_is_a_known_answer() -> None:
    _accepted(**{CHANNEL_PINS_PROPERTY: ["1700000000.000100", "1700000000.000100:1700000060.000200"],
                 CHANNEL_PINS_READ_AT_PROPERTY: READ_AT})
    _accepted(**{CHANNEL_PINS_PROPERTY: [], CHANNEL_PINS_READ_AT_PROPERTY: READ_AT})


def test_the_longest_list_and_entry_are_accepted() -> None:
    _accepted(**{CHANNEL_PINS_PROPERTY: [f"{n}".rjust(CHANNEL_PIN_MAX_LENGTH, "1") for n in range(CHANNEL_PINS_STORED_MAX)],
                 CHANNEL_PINS_READ_AT_PROPERTY: READ_AT})


@pytest.mark.parametrize("props", [
    {CHANNEL_PINS_PROPERTY: ["1.0"]},
    {CHANNEL_PINS_READ_AT_PROPERTY: READ_AT},
    {CHANNEL_PINS_PROPERTY: None, CHANNEL_PINS_READ_AT_PROPERTY: READ_AT},
    {CHANNEL_PINS_PROPERTY: ["1.0"], CHANNEL_PINS_READ_AT_PROPERTY: 1.5},
    {CHANNEL_PINS_PROPERTY: ["1.0"], CHANNEL_PINS_READ_AT_PROPERTY: -1},
    {CHANNEL_PINS_PROPERTY: ["1.0", "1.0"], CHANNEL_PINS_READ_AT_PROPERTY: READ_AT},
    {CHANNEL_PINS_PROPERTY: [""], CHANNEL_PINS_READ_AT_PROPERTY: READ_AT},
    {CHANNEL_PINS_PROPERTY: ["1" * (CHANNEL_PIN_MAX_LENGTH + 1)], CHANNEL_PINS_READ_AT_PROPERTY: READ_AT},
    {CHANNEL_PINS_PROPERTY: [str(n) for n in range(CHANNEL_PINS_STORED_MAX + 1)], CHANNEL_PINS_READ_AT_PROPERTY: READ_AT},
])
def test_refused(props: dict[str, Any]) -> None:
    _refused(**props)
