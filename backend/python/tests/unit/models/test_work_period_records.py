"""Releases and iterations are records stored on the projects node, typed on the way back."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.config.constants.arangodb import (
    RECORD_TYPE_COLLECTION_MAPPING,
    CollectionNames,
    Connectors,
    OriginTypes,
)
from app.models.entities import ProjectRecord, RecordType
from app.models.work_state import StateCategory
from app.schema.node_validator import NodeSchemaValidator
from app.services.graph_db.common.typed_record import typed_record

_SPEC = Path(__file__).resolve().parents[5] / "backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml"
_KINDS = [RecordType.RELEASE, RecordType.ITERATION]


def _period(record_type: RecordType) -> ProjectRecord:
    return ProjectRecord(
        id="rel-1", org_id="org-1", record_name="KEEL 2.4", record_type=record_type,
        external_record_id="jira-version-10001", external_revision_id="fp", version=0,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id="conn-1",
        external_record_group_id="10000", mime_type="text/blocks", inherit_permissions=True,
        status="Released", state_category=StateCategory.DONE,
        start_date=1_788_220_800_000, target_date=1_790_812_800_000, completed_at=1_790_900_000_000,
    )


@pytest.mark.parametrize("kind", _KINDS)
def test_stored_on_the_projects_node(kind: RecordType) -> None:
    assert RECORD_TYPE_COLLECTION_MAPPING[kind.value] == CollectionNames.PROJECTS.value


@pytest.mark.parametrize("kind", _KINDS)
def test_the_record_and_projects_schemas_accept_one(kind: RecordType) -> None:
    record = _period(kind)
    validator = NodeSchemaValidator()
    validator.validate_node(CollectionNames.RECORDS.value, record.to_arango_base_record())
    validator.validate_node(CollectionNames.PROJECTS.value, record.to_arango_record())


@pytest.mark.parametrize("kind", _KINDS)
def test_it_reads_back_typed_with_every_field(kind: RecordType) -> None:
    written = _period(kind)

    read = typed_record(written.to_arango_base_record(), written.to_arango_record())

    assert isinstance(read, ProjectRecord)
    assert read.record_type is kind
    assert (read.status, read.state_category, read.start_date, read.target_date, read.completed_at) == (
        "Released", StateCategory.DONE.value, written.start_date, written.target_date, written.completed_at,
    )
    assert read.external_record_group_id == "10000"


def test_its_context_names_what_it_is() -> None:
    assert "Release Information:" in _period(RecordType.RELEASE).to_llm_context()
    assert "Iteration Information:" in _period(RecordType.ITERATION).to_llm_context()


def test_the_api_spec_lists_them() -> None:
    spec = yaml.safe_load(_SPEC.read_text())
    enums = [
        schema["enum"] for schema in spec["components"]["schemas"].values()
        if isinstance(schema, dict) and "PROJECT" in (schema.get("enum") or [])
    ]
    assert enums, "no record type enum in the spec"
    assert all({"RELEASE", "ITERATION"} <= set(values) for values in enums)
