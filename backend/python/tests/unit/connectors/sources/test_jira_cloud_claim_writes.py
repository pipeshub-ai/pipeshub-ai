"""Jira Cloud writes values chunk 1 as connector claims after each batch's upsert, reads the later chunks in a values
pass beside the sync, and records the coverage of its keys."""

from __future__ import annotations

import asyncio
import json
import logging
from array import array
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.core.attributes.values_passes import (
    MAX_VALUE_PASS_POINTS,
    PassBudget,
    PassBudgetSpent,
    PassStopped,
)
from app.connectors.sources.atlassian.core.read_outcome import JiraReadError
from app.connectors.sources.atlassian.jira.custom_attributes import (
    MAX_FETCHED_ATTRIBUTES,
)
from app.connectors.sources.atlassian.jira_cloud import connector as jira_module
from app.connectors.sources.atlassian.jira_cloud.connector import (
    VALUES_PASS_PAGE_SIZE,
    ValuesPageUnreadable,
    quota_running_low,
)
from app.models import entities
from app.models.entities import RecordType, TicketRecord
from app.modules.attributes import coverage as cov
from app.services.graph_db import attr_rev
from app.services.graph_db.common.record_visibility import RecordVisibility
from tests.support.log_capture import failure_line
from tests.unit.connectors.sources import test_jira_cloud_restricted_comments as rc
from tests.unit.connectors.sources.test_jira_cloud_connector import _make_mock_response
from tests.unit.connectors.sources.test_jira_cloud_custom_attributes import (
    _CT,
    FIELD_LIST,
    _connector,
)

_CT_FLOAT = _CT + "float"
READ_AT = 1_705_708_800_000  # the `updated` of rc._issue


def _ticket(key: str, values: dict[str, Any] | None, updated: int = 1_700_000_000_000, stored: int | None = None) -> TicketRecord:
    return TicketRecord(id=key, org_id="org-cov-1", record_name="Issue", external_record_id=f"ext-{key}", version=1,
                        origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id="conn-jira-cov",
                        record_type=RecordType.TICKET, source_attributes=values, updated_at=updated,
                        source_updated_at=updated if stored is None else stored, source_version=updated)


@pytest.fixture
def claims_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)


async def _loaded() -> Any:  # noqa: ANN401
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    connector.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()
    return connector


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_chunk_one_is_written_for_the_batch_at_the_version_jira_gave_the_read() -> None:
    # t1 is stored as changed (its held-back time) until the claim write lands: the stamp is still the read's.
    connector = await _loaded()
    await connector._write_values_chunk_one([_ticket("t1", {"conn-jira-cov/customfield_10016": 8}, stored=5),
                                             _ticket("t2", None)])
    write = connector.data_entities_processor.data_store_provider.write_claim_chunk
    write.assert_awaited_once()
    connector_id, chunk, keys, reads = write.await_args.args
    assert (connector_id, chunk) == ("conn-jira-cov", 1)
    assert set(keys) == {"conn-jira-cov/customfield_10016", "conn-jira-cov/customfield_10050"}
    assert [(r.record_id, dict(r.values), r.read_at) for r in reads] == [
        ("t1", {"conn-jira-cov/customfield_10016": 8}, 1_700_000_000_000)]


@pytest.mark.asyncio
async def test_nothing_is_written_while_the_release_does_not_write_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
    connector = await _loaded()
    await connector._write_values_chunk_one([_ticket("t1", {"conn-jira-cov/customfield_10016": 8})])
    connector.data_entities_processor.data_store_provider.write_claim_chunk.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_failed_chunk_write_leaves_the_issue_changed_and_on_the_retry_list(caplog: pytest.LogCaptureFixture) -> None:
    connector = await _loaded()
    connector.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock(side_effect=ConnectionError("down"))
    connector._settle_after_dependents["ext-t1"] = 1_700_000_000_000
    await connector._write_values_chunk_one([_ticket("t1", {"conn-jira-cov/customfield_10016": 8}, stored=5)])
    failure_line(caplog.records, "jira.claims.chunk_failed", "unavailable", logging.WARNING, "down", handler="write_first_chunk")
    assert "ext-t1" not in connector._settle_after_dependents
    assert "ext-t1" in connector._issues_to_retry
    assert connector._claims_unwritten


def _claims_connector() -> Any:  # noqa: ANN401
    connector = rc._connector()
    connector._attribute_fields_read = True
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=rc._stored_ticket(1))
    return connector


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_an_issue_takes_the_time_of_its_read_only_after_its_chunk_one_claims_are_written() -> None:
    """No comment or file follows it, yet the issue is stored as changed: the read's time is stored only after the claim
    write, so a write that never lands (a failure, a crash) leaves the next sync reading it again."""
    connector = _claims_connector()
    records, _ = await rc._build(connector, rc._issue([]))
    assert len(records) == 1
    assert rc._ticket(records).source_updated_at == 1 and connector._settle_after_dependents == {"100": READ_AT}
    assert rc._ticket(records).source_version == READ_AT
    order: list[str] = []
    dep = connector.data_entities_processor
    dep.on_new_records, dep.on_record_content_update = AsyncMock(), AsyncMock()
    dep.on_record_metadata_update = AsyncMock(side_effect=lambda r: order.append(f"settle:{r.source_updated_at}"))
    dep.data_store_provider.write_claim_chunk = AsyncMock(side_effect=lambda *a: order.append(f"claims:{a[3][0].read_at}"))
    await connector._process_new_records(records, "PROJ", {"new_count": 0, "updated_count": 0})
    assert order == [f"claims:{READ_AT}", f"settle:{READ_AT}"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_an_issue_whose_claim_write_failed_keeps_its_stored_time_and_is_read_again() -> None:
    connector = _claims_connector()
    records, _ = await rc._build(connector, rc._issue([]))
    dep = connector.data_entities_processor
    dep.on_new_records, dep.on_record_content_update, dep.on_record_metadata_update = AsyncMock(), AsyncMock(), AsyncMock()
    dep.data_store_provider.write_claim_chunk = AsyncMock(side_effect=ConnectionError("down"))
    await connector._process_new_records(records, "PROJ", {"new_count": 0, "updated_count": 0})
    dep.on_record_metadata_update.assert_not_awaited()
    assert "100" in connector._issues_to_retry


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("stored_values", [{"conn-1/customfield_1": "a"}, None])
async def test_a_sync_that_could_not_read_the_field_list_leaves_the_issue_changed_and_on_the_retry_list(
        stored_values: dict | None) -> None:
    """That sync asked Jira for no values, so no chunk-1 claims follow the upsert. Stored at this read's time, the issue
    would be skipped as unchanged by the next sync, which can read the values, until it changed again in Jira."""
    connector = rc._connector()
    assert not connector._attribute_fields_read
    stored = rc._stored_ticket(1)
    stored.source_attributes = stored_values
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stored)
    records, _ = await rc._build(connector, rc._issue([]))
    assert rc._ticket(records).source_updated_at == 1
    assert "100" in connector._issues_to_retry and not connector._settle_after_dependents


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_the_retried_issue_is_read_as_changed_and_its_chunk_one_written_at_its_version() -> None:
    """The next sync, with the field list read, finds the held-back time and writes chunk 1 at the version Jira gives."""
    connector = rc._connector()
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=rc._stored_ticket(1))
    records, _ = await rc._build(connector, rc._issue([]))
    connector._attribute_fields_read = True
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(
        return_value=rc._stored_ticket(rc._ticket(records).source_updated_at))
    records, _ = await rc._build(connector, rc._issue([]))
    dep = connector.data_entities_processor
    dep.on_new_records, dep.on_record_content_update, dep.on_record_metadata_update = AsyncMock(), AsyncMock(), AsyncMock()
    dep.data_store_provider.write_claim_chunk = AsyncMock()
    await connector._process_new_records(records, "PROJ", {"new_count": 0, "updated_count": 0})
    assert [r.read_at for r in dep.data_store_provider.write_claim_chunk.await_args.args[3]] == [READ_AT]
    assert dep.on_record_metadata_update.await_args.args[0].source_updated_at == READ_AT


@pytest.mark.asyncio
async def test_without_claims_an_issue_with_no_dependents_takes_the_time_of_its_read_at_once() -> None:
    connector = _claims_connector()
    records, _ = await rc._build(connector, rc._issue([]))
    assert rc._ticket(records).source_updated_at == READ_AT and not connector._settle_after_dependents


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [True, False])
@pytest.mark.parametrize("stored_values", [{"conn-1/customfield_1": "a"}, None])
async def test_a_reindex_in_claims_mode_leaves_the_issue_changed_for_the_sync_that_writes_its_claims(
        monkeypatch: pytest.MonkeyPatch, claims: bool, stored_values: dict[str, Any] | None) -> None:
    """A reindex writes no claims: storing its read's time would make them stale and the next sync skip the issue. That
    holds when no claim write has landed yet (no stored map): the next sync must still read it and write them."""
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", claims)
    connector = rc._connector()
    rc._stored_below(connector, {})
    rc._reindexable(connector, rc._issue([]))
    stored = rc._stored_issue().model_copy(update={"source_attributes": stored_values})
    connector._retry_in_next_sync = AsyncMock()
    result = await connector._check_and_fetch_updated_issue(stored, {})
    assert result is not None
    assert result[0].source_updated_at == (1 if claims else READ_AT)
    assert result[0].source_version == READ_AT
    # The next sync's JQL keeps its date window, which the issue's new `updated` may fall outside: only the retry
    # list, which ignores that window, is sure to bring it back to the claim writer.
    if claims:
        connector._retry_in_next_sync.assert_awaited_once_with("PROJ", "100")
    else:
        connector._retry_in_next_sync.assert_not_awaited()


def test_in_claims_mode_the_upsert_records_the_source_version_and_leaves_the_map_to_the_claim_writer(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    base = _ticket("t1", {"k": 1}, updated=42).to_arango_base_record()
    assert "sourceAttributes" not in base
    assert base["sourceVersion"] == 42


@pytest.mark.usefixtures("claims_on")
def test_an_issue_stored_as_changed_records_the_version_of_its_read_so_its_older_values_read_as_stale() -> None:
    """Held back to its last complete read (5) until its claims are written, the issue's core fields are still those of
    this read (42). A ``sourceVersion`` of 5 would make values read at 5 look current."""
    base = _ticket("t1", {"k": 1}, updated=42, stored=5).to_arango_base_record()
    assert base["sourceLastModifiedTimestamp"] == 5
    assert base["sourceVersion"] == 42


@pytest.mark.usefixtures("claims_on")
def test_a_claims_upsert_with_no_version_stamp_records_its_source_time_not_the_wall_clock() -> None:
    record = TicketRecord(id="t2", org_id="org-cov-1", record_name="Issue", external_record_id="ext-t2", version=1,
                          origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id="conn-jira-cov",
                          record_type=RecordType.TICKET, source_attributes={"k": 1}, source_updated_at=1_000)
    assert record.to_arango_base_record()["sourceVersion"] == 1_000
    record.source_updated_at = 2_000
    assert record.to_arango_base_record()["sourceVersion"] == 2_000


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize(("full", "failed", "incomplete", "state"), [
    ({"P1"}, [], [], cov.INDEXED), (set(), [], [], cov.BUILDING), ({"P1"}, ["KEY"], [], cov.BUILDING),
    # a new project's pass that skipped an issue or got a partial search returns normally but did not read every issue
    ({"P1"}, [], ["KEY"], cov.BUILDING),
])
async def test_chunk_one_is_indexed_only_after_a_full_read_of_every_project(
        full: set, failed: list, incomplete: list, state: str) -> None:
    connector = await _loaded()

    class _Group:
        external_group_id = "P1"

    await connector._record_attribute_coverage([(_Group(), None)], {
        "full_sync_project_ids": full, "failed_project_keys": failed, "incomplete_project_keys": incomplete})
    stored = await cov.CoverageStore(connector.config_service).load("org-cov-1", "conn-jira-cov")
    assert set(stored.values()) == {state}


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_project_left_out_of_the_sync_keeps_every_key_building() -> None:
    # A project whose record group failed to build is not in the list at all: its issues were never read.
    connector = await _loaded()
    connector._skipped_project_keys = ["SKIP"]

    class _Group:
        external_group_id = "P1"

    complete = await connector._record_attribute_coverage([(_Group(), None)], {
        "full_sync_project_ids": {"P1"}, "failed_project_keys": [], "incomplete_project_keys": []})
    assert complete is False
    stored = await cov.CoverageStore(connector.config_service).load("org-cov-1", "conn-jira-cov")
    assert set(stored.values()) == {cov.BUILDING}


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_chunk_one_stays_building_after_a_full_read_whose_claim_write_failed() -> None:
    connector = await _loaded()
    connector.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock(side_effect=ConnectionError("down"))
    await connector._write_values_chunk_one([_ticket("t1", {"conn-jira-cov/customfield_10016": 8})])

    class _Group:
        external_group_id = "P1"

    await connector._record_attribute_coverage([(_Group(), None)], {"full_sync_project_ids": {"P1"}, "failed_project_keys": []})
    stored = await cov.CoverageStore(connector.config_service).load("org-cov-1", "conn-jira-cov")
    assert set(stored.values()) == {cov.BUILDING}


@pytest.mark.usefixtures("claims_on")
def test_a_connector_without_a_claim_writer_keeps_writing_its_map_in_claims_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA, Connectors.GITHUB_TEAMS}))
    record = _ticket("t1", {"k": 1}, updated=42).model_copy(update={"connector_name": Connectors.GITHUB_TEAMS})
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


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_field_new_to_the_fetched_set_on_an_incremental_sync_is_building_and_the_others_stay_indexed() -> None:
    # One more field than an issue search asks for: removing the first one brings the last into the fetched set.
    fields = [{"id": f"customfield_{20000 + i}", "name": f"Field {i}", "custom": True,
               "schema": {"type": "number", "custom": _CT_FLOAT}} for i in range(MAX_FETCHED_ATTRIBUTES + 1)]
    connector = _connector(_make_mock_response(200, fields))
    await connector._load_attribute_fields()
    connector.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()

    class _Group:
        external_group_id = "P1"

    await connector._record_attribute_coverage([(_Group(), None)], {"full_sync_project_ids": {"P1"}, "failed_project_keys": []})
    connector.data_source.get_fields = AsyncMock(return_value=_make_mock_response(200, fields[1:]))
    await connector._load_attribute_fields()
    await connector._record_attribute_coverage([(_Group(), None)], {"full_sync_project_ids": set(), "failed_project_keys": []})
    stored = await cov.CoverageStore(connector.config_service).load("org-cov-1", "conn-jira-cov")
    newcomer = f"conn-jira-cov/customfield_{20000 + MAX_FETCHED_ATTRIBUTES}"
    assert stored.pop(newcomer) == cov.BUILDING
    assert len(stored) == MAX_FETCHED_ATTRIBUTES - 1
    assert set(stored.values()) == {cov.INDEXED}


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_stored_issue_rewritten_by_a_close_keeps_the_version_its_claims_were_read_at() -> None:
    """A stored record read back without its ``sourceVersion`` fell back to ``source_updated_at``, which the close sets to
    0, so every chunk read at an older version looked current."""
    from app.ee.permission_sync.jira_issue_security import close_stored_issue

    built = _ticket("t1", {"k": 1}, updated=42, stored=5)
    # as stored: the claim writer wrote the map after the upsert that recorded sourceVersion 42
    doc = {**built.to_arango_base_record(), "sourceAttributes": json.dumps({"k": 1})}
    stored = TicketRecord.from_arango_record(built.to_arango_record(), doc)
    assert stored.source_version == 42
    processor = AsyncMock()
    await close_stored_issue(processor, stored)
    written = processor.on_new_records.await_args.args[0][0][0]
    assert written.source_updated_at == 0
    assert written.to_arango_base_record()["sourceVersion"] == 42


# ---- values chunks past the first -------------------------------------------------------------------------------------


def _wide_fields(extra: int = 3) -> list[dict[str, Any]]:
    return [{"id": f"customfield_{20000 + i}", "name": f"Field {i}", "custom": True,
             "schema": {"type": "number", "custom": _CT_FLOAT}} for i in range(MAX_FETCHED_ATTRIBUTES + extra)]


async def _wide_connector() -> Any:  # noqa: ANN401
    connector = _connector(_make_mock_response(200, _wide_fields()))
    await connector._load_attribute_fields()
    connector.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock()
    return connector


def _issue_ticket(issue_id: str) -> TicketRecord:
    return _ticket(f"rec-{issue_id}", {}).model_copy(update={"external_record_id": issue_id})


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_the_issue_search_asks_for_chunk_one_and_the_later_chunk_keeps_its_fields() -> None:
    connector = await _wide_connector()
    chunks = {d.key: d.values_chunk for d in connector._attribute_definitions}
    assert set(chunks.values()) == {1, 2}
    assert {d.key for d in connector._attribute_fields.values()} == {k for k, c in chunks.items() if c == 1}
    # Read again next sync, with a field added ahead of the others: every key keeps its stored chunk.
    connector.data_source.get_fields = AsyncMock(return_value=_make_mock_response(200, [
        {"id": "customfield_10001", "name": "New", "custom": True, "schema": {"type": "number", "custom": _CT_FLOAT}},
        *_wide_fields()]))
    await connector._load_attribute_fields()
    again = {d.key: d.values_chunk for d in connector._attribute_definitions}
    assert {k: again[k] for k in chunks} == chunks
    assert again["conn-jira-cov/customfield_10001"] == 2


def _bulk(status: int, issues: list | None = None, errors: list | None = None,
          headers: dict[str, str] | None = None) -> Any:  # noqa: ANN401
    body = {} if status != 200 else {"issues": issues or [], "issueErrors": errors or []}
    response = _make_mock_response(status, body)
    response.headers = headers or {}
    return response


def _issue(issue_id: str, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"id": issue_id, "fields": {"updated": "2024-01-20T00:00:00.000+0000", **fields}}


async def _values_page(ids: list[int], *answers: Any, points: int = MAX_VALUE_PASS_POINTS,  # noqa: ANN401
                       held: dict[str, int] | None = None) -> Any:  # noqa: ANN401
    """A wide connector's values page fetcher over ``ids``, bulkfetch answering ``answers`` in turn, every id stored."""
    connector = await _wide_connector()
    held = held or {}
    later = [d for d in connector._attribute_definitions if d.values_chunk == 2]
    connector.data_source.bulk_fetch_issues = AsyncMock(side_effect=list(answers))

    async def stored(_: str, external_ids: list[str], visibility: Any = None) -> dict[str, Any]:  # noqa: ANN401
        assert visibility is RecordVisibility.LIVE, "a deleted record is never written"
        return {e: SimpleNamespace(id=f"rec-{e}", source_version=held.get(e, READ_AT)) for e in external_ids}

    connector.data_entities_processor.get_records_by_external_ids = AsyncMock(side_effect=stored)
    budget = PassBudget(points)
    return connector, later, budget, connector._values_page_fetcher(array("q", ids), later, budget)


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_values_pass_page_asks_jira_for_its_chunks_fields_of_the_issues_the_sync_wrote() -> None:
    connector = await _wide_connector()
    await connector._write_values_chunk_one([_issue_ticket("10001"), _issue_ticket("10002"), _issue_ticket("10003")])
    assert list(connector._values_pass_ids) == [10001, 10002, 10003]
    connector, later, budget, fetch = await _values_page(list(connector._values_pass_ids), None)
    field_id = later[0].key.rsplit("/", 1)[1]
    connector.data_source.bulk_fetch_issues.side_effect = [_bulk(200, [
        _issue("10001", **{field_id: 3}), _issue("10003"), _issue("10002"),
    ])]
    reads, cursor = await fetch(None)
    assert cursor is None
    kwargs = connector.data_source.bulk_fetch_issues.await_args.kwargs
    assert kwargs["issueIdsOrKeys"] == ["10001", "10002", "10003"]
    assert set(kwargs["fields"]) == {d.key.rsplit("/", 1)[1] for d in later} | {"updated"}
    assert [(r.record_id, dict(r.values), r.read_at) for r in reads] == [
        ("rec-10001", {later[0].key: 3}, READ_AT), ("rec-10003", {}, READ_AT), ("rec-10002", {}, READ_AT)]
    assert (budget.calls, budget.spent) == (1, 4), "one point a call and one an issue returned"


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_stored_issue_answered_without_a_version_leaves_the_chunk_unfinished() -> None:
    # Dropped, it would let the page end the chunk, and the chunk's keys would read indexed for an issue never stamped.
    # The page's other reads are still written.
    _, _, budget, fetch = await _values_page([10001, 10002], _bulk(200, [_issue("10001"), {"id": "10002", "fields": {}}]))
    reads, _ = await fetch(None)
    assert [r.record_id for r in reads] == ["rec-10001"]
    assert budget.unread == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_an_issue_changed_since_the_sync_read_it_waits_for_the_next_sync() -> None:
    # Its access may have changed with it: the sync reads the issue and its grants first.
    _, _, budget, fetch = await _values_page([10001, 10002], _bulk(200, [_issue("10001"), _issue("10002")]),
                                             held={"10002": READ_AT - 1})
    reads, _ = await fetch(None)
    assert [r.record_id for r in reads] == ["rec-10001"]
    assert budget.unread == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_an_issue_changed_past_the_syncs_window_writes_no_value() -> None:
    # The sync read it inside its modified-before bound; it changed after. Nothing read past that version is written.
    _, _, budget, fetch = await _values_page([10001], _bulk(200, [_issue("10001")]), held={"10001": READ_AT - 60_000})
    reads, _ = await fetch(None)
    assert reads == [] and budget.unread == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize("failure", [httpx.ConnectError("reset"), RuntimeError("bad answer")])
async def test_a_reask_that_fails_keeps_the_first_answers_reads(failure: Exception) -> None:
    connector, _, budget, fetch = await _values_page(
        [10001, 10002], _bulk(200, [_issue("10001")], errors=[{"id": "10002", "errorMessage": "retry"}]), failure)
    reads, _ = await fetch(None)
    assert [r.record_id for r in reads] == ["rec-10001"]
    assert connector.data_source.bulk_fetch_issues.await_count == 2
    assert budget.unread == 1, "the chunk stays unfinished"


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_values_page_counts_a_call_that_raised_as_attempted() -> None:
    _, _, budget, fetch = await _values_page([10001], httpx.ConnectError("reset"))
    with pytest.raises(httpx.ConnectError):
        await fetch(None)
    assert (budget.attempts, budget.calls) == (1, 0)


def test_the_jira_cloud_connector_holds_no_graph_client() -> None:
    source = Path(jira_module.__file__).read_text()
    assert "graph_provider" not in source, "lookups and writes go through the data store"


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_budget_spent_on_the_reask_keeps_the_first_answers_reads() -> None:
    connector, _, budget, fetch = await _values_page(
        [10001, 10002], _bulk(200, [_issue("10001")], errors=[{"id": "10002", "errorMessage": "retry"}]),
        _bulk(200, [_issue("10002")]), points=3)
    reads, _ = await fetch(None)
    assert [r.record_id for r in reads] == ["rec-10001"], "the issue already paid for is written"
    assert connector.data_source.bulk_fetch_issues.await_count == 1
    assert budget.spent_out and budget.unread == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_values_page_follows_its_cursor_through_every_id() -> None:
    ids = list(range(10001, 10001 + VALUES_PASS_PAGE_SIZE + 2))
    _, _, budget, fetch = await _values_page(ids, _bulk(200, [_issue(str(i)) for i in ids[:VALUES_PASS_PAGE_SIZE]]),
                                              _bulk(200, [_issue(str(i)) for i in ids[VALUES_PASS_PAGE_SIZE:]]))
    first, cursor = await fetch(None)
    assert (len(first), cursor) == (VALUES_PASS_PAGE_SIZE, str(VALUES_PASS_PAGE_SIZE))
    rest, cursor = await fetch(cursor)
    assert (len(rest), cursor) == (2, None)
    assert budget.spent == (1 + VALUES_PASS_PAGE_SIZE) + (1 + 2)


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_ids_jira_could_not_return_are_asked_for_again_and_the_page_is_done_once_answered() -> None:
    connector, _, budget, fetch = await _values_page(
        [10001, 10002, 10003],
        _bulk(200, [_issue("10001")], errors=[{"id": "10002", "errorMessage": "payload"},
                                              {"id": "10003", "errorMessage": "retry"}]),
        _bulk(200, [_issue("10002"), _issue("10003")]))
    reads, cursor = await fetch(None)
    assert ({r.record_id for r in reads}, cursor) == ({"rec-10001", "rec-10002", "rec-10003"}, None)
    asked = [c.kwargs["issueIdsOrKeys"] for c in connector.data_source.bulk_fetch_issues.await_args_list]
    assert asked == [["10001", "10002", "10003"], ["10002", "10003"]], "only the ids left unanswered"
    assert budget.spent == (1 + 1) + (1 + 2)


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_page_with_ids_still_unanswered_writes_what_it_read_and_is_never_read_as_complete() -> None:
    _, _, budget, fetch = await _values_page(
        [10001, 10002], _bulk(200, [_issue("10001")], errors=[{"id": "10002", "errorMessage": "payload"}]),
        _bulk(200, [], errors=[{"id": "10002", "errorMessage": "payload"}]))
    reads, _ = await fetch(None)
    assert [r.record_id for r in reads] == ["rec-10001"]
    assert budget.unread == 1
    _, _, _, fetch = await _values_page([10001], _bulk(200, [], errors=[{"errorMessage": "no id"}]))
    with pytest.raises(ValuesPageUnreadable):
        await fetch(None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_an_id_in_neither_issues_nor_errors_is_gone_by_jiras_documented_sign_and_not_written() -> None:
    # bulkfetch: "Issues which aren't found or that the user doesn't have permission to view won't be returned in
    # this list" (issueErrors), nor in issues.
    connector, _, _, fetch = await _values_page([10001, 10002], _bulk(200, [_issue("10001")]))
    reads, cursor = await fetch(None)
    assert ([r.record_id for r in reads], cursor) == (["rec-10001"], None)
    assert connector.data_source.bulk_fetch_issues.await_count == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_failed_or_unreadable_values_page_raises_and_is_never_read_as_empty() -> None:
    _, _, _, fetch = await _values_page([10001], _bulk(400))
    with pytest.raises(JiraReadError):
        await fetch(None)
    response = _make_mock_response(200, {"warnings": []})
    response.headers = {}
    _, _, _, fetch = await _values_page([10001], response)
    with pytest.raises(ValuesPageUnreadable):
        await fetch(None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
@pytest.mark.parametrize(("status", "reason", "stopped"), [
    (429, "jira-quota-global-based", "quota"), (429, "jira-quota-tenant-based", "quota"),
    (429, "jira-burst-based", "throttled"), (503, None, "throttled")])
async def test_a_throttled_values_page_stops_the_passes_and_is_never_retried(
        monkeypatch: pytest.MonkeyPatch, status: int, reason: str | None, stopped: str) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(jira_module.asyncio, "sleep", sleep)
    headers = {"Retry-After": "1847", **({"RateLimit-Reason": reason} if reason else {})}
    connector, _, budget, fetch = await _values_page([10001], _bulk(status, headers=headers),
                                                     _bulk(200, [_issue("10001")]))
    with pytest.raises(PassStopped) as raised:
        await fetch(None)
    assert raised.value.signal == stopped
    assert connector.data_source.bulk_fetch_issues.await_count == 1
    sleep.assert_not_awaited()
    assert budget.calls == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_values_page_is_one_http_call_whatever_jira_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    # A retry inside one budget check would make calls the budget never counted.
    monkeypatch.setattr(jira_module.asyncio, "sleep", AsyncMock())
    connector, _, budget, fetch = await _values_page([10001], _bulk(502), _bulk(502), _bulk(200, [_issue("10001")]))
    with pytest.raises(JiraReadError):
        await fetch(None)
    assert connector.data_source.bulk_fetch_issues.await_count == 1
    assert budget.calls == 1
    connector, _, budget, fetch = await _values_page([10001], httpx.ConnectError("reset"), _bulk(200, [_issue("10001")]))
    with pytest.raises(httpx.ConnectError):
        await fetch(None)
    assert connector.data_source.bulk_fetch_issues.await_count == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_quota_running_low_with_ids_unanswered_returns_what_it_read_and_asks_no_more() -> None:
    low = {"X-RateLimit-NearLimit": "true"}
    connector, _, budget, fetch = await _values_page(
        [10001, 10002], _bulk(200, [_issue("10001")], errors=[{"id": "10002", "errorMessage": "retry"}], headers=low),
        _bulk(200, [_issue("10002")]))
    reads, _ = await fetch(None)
    assert [r.record_id for r in reads] == ["rec-10001"], "the issue already paid for is written"
    assert connector.data_source.bulk_fetch_issues.await_count == 1
    assert budget.stopped == "quota_low", "the chunk stays unfinished"


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_the_syncs_own_calls_still_wait_out_a_429() -> None:
    connector = await _wide_connector()
    call = AsyncMock(side_effect=[_bulk(429, headers={"Retry-After": "0"}), _bulk(200, [])])
    response = await connector._call_with_retry(call, ctx="test")
    assert (response.status, call.await_count) == (200, 2)


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_quota_running_low_writes_the_page_in_hand_and_makes_no_further_call() -> None:
    ids = list(range(10001, 10001 + VALUES_PASS_PAGE_SIZE + 1))
    low = {"RateLimit-Policy": '"global-app-quota";q=65000;w=3600', "RateLimit": '"global-app-quota";r=11000;t=600'}
    connector, _, _, fetch = await _values_page(
        ids, _bulk(200, [_issue(str(i)) for i in ids[:VALUES_PASS_PAGE_SIZE]], headers=low))
    reads, cursor = await fetch(None)
    assert len(reads) == VALUES_PASS_PAGE_SIZE and cursor is not None
    with pytest.raises(PassStopped) as raised:
        await fetch(cursor)
    assert raised.value.signal == "quota_low"
    assert connector.data_source.bulk_fetch_issues.await_count == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_page_that_could_overrun_the_points_budget_is_never_asked_for() -> None:
    connector, _, _, fetch = await _values_page([10001, 10002], _bulk(200, []), points=2)
    with pytest.raises(PassBudgetSpent):
        await fetch(None)
    assert connector.data_source.bulk_fetch_issues.await_count == 0


@pytest.mark.parametrize(("headers", "low"), [
    ({}, False),
    ({"X-RateLimit-NearLimit": "true"}, True),
    ({"x-ratelimit-nearlimit": "false"}, False),
    ({"RateLimit-Policy": '"global-app-quota";q=65000;w=3600', "RateLimit": '"global-app-quota";t=3200'}, False),
    ({"RateLimit-Policy": '"global-app-quota";q=65000;w=3600', "RateLimit": '"global-app-quota";r=20000;t=600'},
     False),
    ({"RateLimit-Policy": '"global-app-quota";q=65000;w=3600', "RateLimit": '"global-app-quota";r=11000;t=600'},
     True),
    ({"Beta-RateLimit-Policy": '"tenant-app-quota";q=500000;w=3600', "Beta-RateLimit": '"tenant-app-quota";r=100;t=9'},
     True),
    # The per-second burst policy is not the hourly quota.
    ({"Beta-RateLimit-Policy": '"global-app-quota";q=65000;w=3600,"jira-burst-based";q=100;w=1',
      "Beta-RateLimit": '"global-app-quota";t=200,"jira-burst-based";r=1;t=1'}, False),
    # The docs define these as the per-second request rate on a normal answer.
    ({"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "1"}, False),
    ({"RateLimit": '"global-app-quota";r=oops'}, False),
])
def test_quota_running_low_reads_jiras_rate_limit_headers(headers: dict[str, str], low: bool) -> None:
    assert quota_running_low(headers) is low


def test_quota_running_low_reads_no_headers_as_plenty() -> None:
    assert quota_running_low(MagicMock()) is False and quota_running_low(None) is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_no_ids_are_kept_and_no_pass_starts_while_every_field_fits_in_chunk_one() -> None:
    connector = await _loaded()
    await connector._write_values_chunk_one([_issue_ticket("10001")])
    assert len(connector._values_pass_ids) == 0
    connector._start_values_passes(complete=True)
    assert connector._values_passes is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_the_values_passes_run_beside_the_sync_and_a_stop_cancels_them(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = await _wide_connector()
    await connector._write_values_chunk_one([_issue_ticket("10001")])
    started, seen = asyncio.Event(), {}

    async def passes(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        seen.update(kwargs, connector_id=args[3])
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(jira_module, "run_values_passes", passes)
    connector._start_values_passes(complete=True)
    task = connector._values_passes
    assert task is not None and len(connector._values_pass_ids) == 0, "the next sync collects its own ids"
    await started.wait()
    assert (seen["connector_id"], seen["complete"]) == ("conn-jira-cov", True)
    await connector._stop_values_passes()
    assert task.cancelled() and connector._values_passes is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_the_sync_waits_for_finished_passes_and_a_bug_in_them_does_not_fail_it(
        monkeypatch: pytest.MonkeyPatch) -> None:
    connector = await _wide_connector()
    await connector._write_values_chunk_one([_issue_ticket("10001")])

    async def broken(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise RuntimeError("bug")

    monkeypatch.setattr(jira_module, "run_values_passes", broken)
    connector._start_values_passes(complete=False)
    await connector._join_values_passes()
    assert connector._values_passes is None
