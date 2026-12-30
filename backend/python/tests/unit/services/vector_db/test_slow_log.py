"""db.query.slow for the vector store: one record per slow governed call, describing what was asked without a value."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.services.vector_db import slow_log, traffic
from app.services.vector_db.models import FieldCondition, FilterExpression
from app.services.vector_db.traffic import govern_vector_traffic, reset_vector_traffic
from app.utils.logger import log_record_fields

if TYPE_CHECKING:
    from collections.abc import Iterator

SECRET = "6b0318a3504e1973f2968023"


class _Store:
    def get_service_name(self) -> str:
        return "qdrant"

    async def query_nearest_points(self, collection_name: str, requests: list) -> list:
        return []

    async def upsert_points(self, collection_name: str, points: list) -> None:
        return None

    async def scroll(self, collection_name: str, scroll_filter: FilterExpression, limit: int, with_payload: bool = True) -> list:
        return []

    async def create_index(self, collection_name: str, field_name: str, field_schema: dict) -> None:
        return None


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[logging.LogRecord]]:
    reset_vector_traffic()
    seen: list[logging.LogRecord] = []
    handler = logging.Handler(logging.DEBUG)
    handler.emit = seen.append  # type: ignore[method-assign]
    slow_log.logger.addHandler(handler)
    monkeypatch.setattr(slow_log.logger, "level", logging.DEBUG)
    yield seen
    slow_log.logger.removeHandler(handler)
    reset_vector_traffic()


def _took(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Every governed call takes *seconds* on the clock both the lane and the record read."""
    monkeypatch.setattr(traffic, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(slow_log, "time", SimpleNamespace(monotonic=lambda: seconds))
    monkeypatch.setattr(slow_log, "loop_held_seconds", lambda since: 0.25)
    monkeypatch.setattr(traffic, "loop_held_seconds", lambda since: 0.0)


def _filter() -> FilterExpression:
    return FilterExpression(
        must=[FieldCondition(key="metadata.orgId", value=SECRET)],
        should=[FieldCondition(key="connectorIds", values=[SECRET, "b"]), FieldCondition(key=f"acl.{SECRET}", value=True)],
    )


async def caller_of_the_store(store: _Store) -> None:
    await store.scroll("records", _filter(), 50, with_payload=False)


@pytest.mark.asyncio
async def test_a_slow_search_is_described_by_its_fields_and_sizes_never_a_value(records: list, monkeypatch: pytest.MonkeyPatch) -> None:
    store = govern_vector_traffic(_Store(), None)
    _took(monkeypatch, 1.2)
    await caller_of_the_store(store)
    (record,) = records
    fields = log_record_fields(record)
    assert record.getMessage() == "db.query.slow" and record.levelno == logging.INFO
    assert (fields["backend"], fields["db_system"], fields["op"], fields["collection"]) == ("qdrant", "qdrant", "scroll", "records")
    assert fields["statement"] == "scroll scroll_filter=must(metadata.orgId) should(acl.?,connectorIds[])"
    assert fields["fingerprint"] == slow_log.statement_fingerprint(fields["statement"]) and len(fields["fingerprint"]) == 16
    assert (fields["arg_limit"], fields["arg_with_payload"]) == (50, False)
    assert (fields["duration_ms"], fields["loop_held_ms"], fields["threshold_ms"], fields["outcome"]) == (1200, 250, 1000, "success")
    assert fields["caller"] == "test_slow_log.caller_of_the_store"
    assert SECRET not in str(fields)


@pytest.mark.asyncio
async def test_a_search_batch_names_each_distinct_filter_and_how_many_were_asked(records: list, monkeypatch: pytest.MonkeyPatch) -> None:
    store = govern_vector_traffic(_Store(), None)
    _took(monkeypatch, 1.0)
    requests = [SimpleNamespace(filter=_filter(), limit=10), SimpleNamespace(filter=_filter(), limit=10), SimpleNamespace(filter=None)]
    await store.query_nearest_points("records", requests)
    fields = log_record_fields(records[0])
    assert (fields["arg_requests"], fields["arg_requests_limit"]) == (3, 10)
    assert fields["statement"] == "query_nearest_points requests.filter=must(metadata.orgId) should(acl.?,connectorIds[])"


@pytest.mark.asyncio
async def test_a_write_has_its_own_threshold_once_per_batch_of_points(records: list, monkeypatch: pytest.MonkeyPatch) -> None:
    store = govern_vector_traffic(_Store(), None)
    _took(monkeypatch, 1.9)
    await store.upsert_points("records", [object()] * 10)
    assert records == []
    _took(monkeypatch, 2.0)
    await store.upsert_points("records", [object()] * 10)
    assert log_record_fields(records[0])["arg_points"] == 10 and log_record_fields(records[0])["threshold_ms"] == 2000
    records.clear()
    await store.upsert_points("records", [object()] * (traffic.UPSERT_SLOW_BATCH_POINTS + 1))  # two batches: 4 s allowed
    assert records == []


@pytest.mark.asyncio
async def test_fast_calls_index_builds_and_a_threshold_of_zero_write_nothing(records: list, monkeypatch: pytest.MonkeyPatch) -> None:
    store = govern_vector_traffic(_Store(), None)
    _took(monkeypatch, 0.999)
    await caller_of_the_store(store)
    _took(monkeypatch, 60.0)
    await store.create_index("records", "f", {})
    monkeypatch.setenv(slow_log.SEARCH_ENV, "0")
    await caller_of_the_store(store)
    assert records == []
    monkeypatch.setenv("DB_SLOW_QUERY_LEVEL", "WARNING")
    monkeypatch.setenv(slow_log.SEARCH_ENV, "500")
    monkeypatch.setenv("DB_SLOW_QUERY_STATEMENT", "off")
    await caller_of_the_store(store)
    fields = log_record_fields(records[0])
    assert records[0].levelno == logging.WARNING and fields["threshold_ms"] == 500
    assert "statement" not in fields and len(fields["fingerprint"]) == 16
