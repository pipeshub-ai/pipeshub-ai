"""Jira Cloud writes values chunk 1 as connector claims after each batch's upsert, and the coverage of its keys."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.models import entities
from app.models.entities import RecordType, TicketRecord
from app.modules.attributes import coverage as cov
from app.services.graph_db import attr_rev
from tests.unit.connectors.sources.test_jira_cloud_connector import _make_mock_response
from tests.unit.connectors.sources.test_jira_cloud_custom_attributes import (
    FIELD_LIST,
    _connector,
)


def _ticket(key: str, values: dict[str, Any] | None, updated: int = 1_700_000_000_000) -> TicketRecord:
    return TicketRecord(id=key, org_id="org-cov-1", record_name="Issue", external_record_id=f"ext-{key}", version=1,
                        origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id="conn-jira-cov",
                        record_type=RecordType.TICKET, source_attributes=values, source_updated_at=updated)


@pytest.fixture
def claims_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTES_WRITE", True)
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)


async def _loaded() -> Any:  # noqa: ANN401
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    connector.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()
    return connector


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_chunk_one_is_written_for_the_batch_at_the_version_the_upsert_recorded() -> None:
    connector = await _loaded()
    await connector._write_values_chunk_one([_ticket("t1", {"conn-jira-cov/customfield_10016": 8}), _ticket("t2", None)])
    write = connector.data_entities_processor.data_store_provider.write_claim_chunk
    write.assert_awaited_once()
    connector_id, chunk, keys, reads = write.await_args.args
    assert (connector_id, chunk) == ("conn-jira-cov", 1)
    assert set(keys) == {"conn-jira-cov/customfield_10016", "conn-jira-cov/customfield_10050"}
    assert [(r.record_id, dict(r.values), r.read_at) for r in reads] == [
        ("t1", {"conn-jira-cov/customfield_10016": 8}, 1_700_000_000_000)]


@pytest.mark.asyncio
async def test_nothing_is_written_while_the_release_does_not_write_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTES_WRITE", True)
    connector = await _loaded()
    await connector._write_values_chunk_one([_ticket("t1", {"conn-jira-cov/customfield_10016": 8})])
    connector.data_entities_processor.data_store_provider.write_claim_chunk.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_failed_chunk_write_is_logged_and_the_sync_goes_on(caplog: pytest.LogCaptureFixture) -> None:
    connector = await _loaded()
    connector.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock(side_effect=ConnectionError("down"))
    await connector._write_values_chunk_one([_ticket("t1", {"conn-jira-cov/customfield_10016": 8})])
    assert any(r.getMessage() == "jira.claims.chunk_failed" for r in caplog.records)
    assert "down" not in caplog.text


def test_in_claims_mode_the_upsert_records_the_source_version_and_leaves_the_map_to_the_claim_writer(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTES_WRITE", True)
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    base = _ticket("t1", {"k": 1}, updated=42).to_arango_base_record()
    assert "sourceAttributes" not in base
    assert base["sourceVersion"] == 42


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize(("full", "failed", "state"), [({"P1"}, [], cov.INDEXED), (set(), [], cov.BUILDING),
                                                        ({"P1"}, ["KEY"], cov.BUILDING)])
async def test_chunk_one_is_indexed_only_after_a_full_read_of_every_project(full: set, failed: list, state: str) -> None:
    connector = await _loaded()

    class _Group:
        external_group_id = "P1"

    await connector._record_attribute_coverage([(_Group(), None)], {"full_sync_project_ids": full, "failed_project_keys": failed})
    stored = await cov.CoverageStore(connector.config_service).load("org-cov-1", "conn-jira-cov")
    assert set(stored.values()) == {state}


@pytest.mark.usefixtures("claims_on")
def test_a_connector_without_a_claim_writer_keeps_writing_its_map_in_claims_mode() -> None:
    record = _ticket("t1", {"k": 1}, updated=42).model_copy(update={"connector_name": Connectors.GITHUB})
    base = record.to_arango_base_record()
    assert json.loads(base["sourceAttributes"]) == {"k": 1}
    assert "sourceVersion" not in base


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_jira_connector_writes_claims_only_when_its_own_records_do() -> None:
    # Jira Cloud Personal shares this code; its records name it, and their upsert keeps writing the map, so no claim write
    connector = await _loaded()
    assert connector._writes_claims()
    connector.connector_name = Connectors.JIRA_CLOUD_PERSONAL
    assert not connector._writes_claims()
    await connector._write_values_chunk_one([_ticket("t1", {"k": 1})])
    connector.data_entities_processor.data_store_provider.write_claim_chunk.assert_not_awaited()
