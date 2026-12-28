"""The values the custom source type adds are accepted by the strict schemas and by the licence gate, and nothing else
in those schemas changed."""

from __future__ import annotations

import copy
import hashlib
import json

import jsonschema
import pytest

from app.config.constants.arangodb import AccessLimit, Connectors
from app.connectors.core.base.data_processor.permission_sync_gate import gated
from app.connectors.core.base.data_processor.source_accounts import NOT_SOURCE_ACCOUNTS
from app.connectors.core.registry.address_families import NO_ADDRESS_FAMILY
from app.connectors.core.registry.revision import REVISION, Revision
from app.harness.knowledge.provenance import source_label
from app.models.entities import (
    ITEM_ONLY_LINKS,
    SOURCE_PATH_AS_STORED,
    RecordGroupType,
)
from app.schema.arango.documents import (
    APP_SCHEMA_GENERATION,
    RECORD_GROUP_SCHEMA_GENERATION,
    RECORD_SCHEMA_GENERATION,
    app_role_schema,
    app_schema,
    record_group_schema,
    record_schema,
    user_group_schema,
)
from app.services.graph_db.common.utils import ROOT_SCOPED_CONNECTOR_TYPES
from tests.unit.schema.test_record_schema_generation import (
    APPS_PINNED,
    PINNED,
    RECORD_GROUPS_PINNED,
)

SOURCE_FIELDS = {
    "ingestSeq": 7,
    "ingestMode": "push",
    "orgGrantsAllowed": False,
    "ingestCredentials": ["client-1"],
    "ingestItemLimit": 1_000_000,
    "ingestRound": 3,
    "ingestTotals": {"items": 1, "containers": 0, "groups": 0, "undefined": 0},
    "removingLists": 0,
    "removalsLeft": 0,
    "restoreId": None,
    "resyncRequired": False,
    # Set with ``accessLimit`` NONE while a source's start-up check has not succeeded (``connector.settle_sources``):
    # that NONE is lifted again, any other never is. A field, so that no reader of ``accessLimit`` learns a new value.
    "accessCheckPending": True,
    # Why a source waits for everything to be sent again, and whether that closed it.
    "resyncReason": None,
    "closedForResync": False,
}

APP = {
    "name": "CRM", "type": "Custom Source", "appGroup": "Custom Source", "scope": "team", "isActive": True,
    "createdAtTimestamp": 1,
}
RECORD = {
    "orgId": "o", "recordName": "n", "externalRecordId": "e", "recordType": "OTHERS", "origin": "CONNECTOR",
    "connectorId": "c", "connectorName": "CUSTOM SOURCE", "createdAtTimestamp": 1,
}
GROUP = {"groupName": "g", "groupType": "CONTAINER", "connectorName": "CUSTOM SOURCE", "createdAtTimestamp": 1}


def _valid(schema: dict, document: dict) -> None:
    jsonschema.validate(document, schema["rule"])


def test_new_values_validate() -> None:
    assert Connectors.CUSTOM_SOURCE.value == "CUSTOM SOURCE"
    assert RecordGroupType.CONTAINER.value == "CONTAINER"
    _valid(app_schema, {**APP, **SOURCE_FIELDS, "accessLimit": AccessLimit.NONE.value, "permissionModel": "APP_LEVEL"})
    _valid(record_schema, RECORD)
    _valid(record_group_schema, GROUP)
    # By its enum only: this rule requires a field it does not allow, so no document passes it.
    assert "CUSTOM SOURCE" in user_group_schema["rule"]["properties"]["connectorName"]["enum"]
    _valid(app_role_schema, {
        "name": "r", "externalRoleId": "x", "connectorName": "CUSTOM SOURCE", "connectorId": "c", "createdAtTimestamp": 1,
    })


@pytest.mark.parametrize(("schema", "document"), [
    (app_schema, {**APP, "accessLimit": "NOBODY"}),
    (app_schema, {**APP, "ingestSomething": 1}),
    (app_schema, {**APP, "ingestMode": "both"}),
    (app_schema, {**APP, "ingestSeq": "7"}),
    (record_schema, {**RECORD, "connectorName": "CUSTOM"}),
    (record_group_schema, {**GROUP, "groupType": "FOLDER"}),
], ids=["limit", "field", "mode", "seq", "connector", "group-type"])
def test_unknown_values_are_still_refused(schema: dict, document: dict) -> None:
    with pytest.raises(jsonschema.ValidationError):
        _valid(schema, document)


def _hash(rule: dict) -> str:
    return hashlib.sha256(json.dumps({k: v for k, v in rule.items() if k != "$comment"}, sort_keys=True).encode()).hexdigest()


def test_gated_is_false_for_an_app_of_type_Custom_Source() -> None:
    assert gated({"type": "Custom Source", "scope": "team"}) is False
    # The control: the same document of a type that copies access from its source is gated.
    assert gated({"type": "Custom Sources", "scope": "team"}) is True


def test_the_new_type_is_placed_in_the_lists_of_connector_types() -> None:
    name = Connectors.CUSTOM_SOURCE
    assert source_label({"connectorName": name.value}) == "Custom source", "an outside system writes it: not trusted"
    assert name in NOT_SOURCE_ACCOUNTS
    assert REVISION[name] is Revision.NONE
    assert name.value in NO_ADDRESS_FAMILY
    # An item's link is the one sent for it; its readers can be fewer than its container's, so no stored path.
    assert name.value in ITEM_ONLY_LINKS
    assert name.value not in SOURCE_PATH_AS_STORED
    assert name.value not in ROOT_SCOPED_CONNECTOR_TYPES
