"""On Neo4j, ArangoDB and PostgreSQL: a chat record's row carries who posted it, and each field's buckets, its
not-known bucket included, are pinned on one small workspace. Groups come from admitted rows only.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, PG_CORE_URL (a backend the job names that is
unreachable fails the test).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.slack.common.writers import message_app_fields
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.evaluate import groups, may_be_in_another_group
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import Pushdown
from tests.integration.graph_db.test_chat_channel_fields_real_backends import (
    _message,
    store_on,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


# Here and not taken from the file above: a file's PostgreSQL cases are found by its own fixture (scripts/pg_shared_graph_files.py).
@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str, str, dict]]:
    async with store_on(request.param, monkeypatch) as made:
        yield made


UNKNOWN = "(not known)"
GOLDENS: dict[str, dict[str, int]] = {
    "writer_kind": {"HUMAN": 1, "APP": 2, "MIXED": 1, UNKNOWN: 1},
    "posting_app": {"app:A1": 2, "app:B2": 1, UNKNOWN: 2},
}


async def _rows(graph: Any, org: str, run: str, made: dict, admit: list[str] | None = None) -> list[dict[str, Any]]:  # noqa: ANN401
    def message(name: str, kind: str | None = None, ids: list[str] | None = None, names: list[str] | None = None) -> Any:  # noqa: ANN401
        record = _message(org, run, name, None)
        record.writer_kind, record.app_ids, record.app_names = kind, ids, names
        return record

    records = [
        message("human", "HUMAN", [], []),
        message("deploy", "APP", ["A1"], ["Deploy Bot"]),
        message("mixed", "MIXED", ["A1", "B2"], ["Release Bot", ""]),
        message("many", "APP"),             # more apps than the bound: the kind is known, the apps are not
        message("old"),                     # saved before the fields existed
        message("hidden", "APP", ["A1"], ["Secret Bot"]),
    ]
    await graph.batch_upsert_records(records)
    made[CollectionNames.RECORDS.value] = {r.id for r in records}
    ids = admit if admit is not None else [r.id for r in records if not r.id.endswith("-hidden")]
    return await graph.get_record_query_rows(org, admitted=AdmittedIds.for_system_job(org, ids), pushdown=Pushdown())


def _buckets(field: str, rows: list[dict[str, Any]]) -> dict[str, int]:
    query = RecordQuery.model_validate({"group_by": {"field": field}})
    out = {g.key: g.count for g in groups(query, rows)}
    out[UNKNOWN] = sum(may_be_in_another_group(query, r) for r in rows)
    return out


async def test_a_chat_row_carries_who_posted_it(store: tuple[Any, str, str, dict]) -> None:
    graph, org, run, made = store
    rows = {r["_key"]: r.get("message") or {} for r in await _rows(graph, org, run, made)}
    assert (rows[f"{run}-mixed"].get("writerKind"), rows[f"{run}-mixed"].get("appIds"),
            rows[f"{run}-mixed"].get("appNames")) == ("MIXED", ["A1", "B2"], ["Release Bot", ""])
    assert rows[f"{run}-human"].get("appIds") == []
    assert rows[f"{run}-old"].get("writerKind") is None and rows[f"{run}-old"].get("appIds") is None


async def test_each_field_reads_its_golden_buckets(store: tuple[Any, str, str, dict]) -> None:
    graph, org, run, made = store
    rows = await _rows(graph, org, run, made)
    assert {field: _buckets(field, rows) for field in GOLDENS} == GOLDENS


async def test_an_app_seen_only_in_a_record_the_asker_cannot_read_is_in_no_group(store: tuple[Any, str, str, dict]) -> None:
    graph, org, run, made = store
    rows = await _rows(graph, org, run, made, admit=[f"{run}-human", f"{run}-old"])
    shown = groups(RecordQuery.model_validate({"group_by": {"field": "posting_app"}}), rows)
    assert shown == []
    labels = {g.label for g in groups(RecordQuery.model_validate({"group_by": {"field": "posting_app"}}),
                                      await _rows(graph, org, run, made))}
    assert "Secret Bot" not in labels, "the newest name is read from admitted rows only"


DEPLOY = {"ts": "1.0", "bot_id": "B1", "app_id": "A1", "bot_profile": {"app_id": "A1", "name": "Deploy Bot"}, "text": "x"}
# Slackbot posts as an app and names none.
SLACKBOT = {"ts": "2.0", "user": "USLACKBOT", "text": "reminder"}


async def test_a_burst_re_saved_with_an_app_that_names_none_no_longer_holds_the_earlier_apps(
    store: tuple[Any, str, str, dict],
) -> None:
    """A burst keeps its id as it grows, so the second save merges into the first's document: a left-out list kept
    A1 as the record's whole list, and a posting_app answer read it as exact."""
    graph, org, run, made = store
    record = _message(org, run, "burst", None)
    for name, value in message_app_fields([DEPLOY]).items():
        setattr(record, name, value)
    await graph.batch_upsert_records([record])
    made[CollectionNames.RECORDS.value] = {record.id}
    for name, value in message_app_fields([DEPLOY, SLACKBOT]).items():
        setattr(record, name, value)
    await graph.batch_upsert_records([record])
    rows = await graph.get_record_query_rows(org, admitted=AdmittedIds.for_system_job(org, [record.id]),
                                             pushdown=Pushdown())
    message = rows[0].get("message") or {}
    assert (message.get("writerKind"), message.get("appIds"), message.get("appNames")) == ("APP", None, None)
    query = RecordQuery.model_validate({"group_by": {"field": "posting_app"}})
    assert groups(query, rows) == [] and may_be_in_another_group(query, rows[0])


async def test_the_skipped_mark_and_its_bound_are_written_lowered_and_cleared_together(
    store: tuple[Any, str, str, dict],
) -> None:
    """The processor's writes of ``appMessagesSkipped`` and ``appMessagesSkippedFrom`` on the app document: the bound is
    read back as stored, only lowered by its writer, and a clear leaves neither behind."""
    from types import SimpleNamespace

    from app.config.constants.arangodb import Connectors
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    graph, org, run, made = store
    app_id, now = f"{run}-slack", get_epoch_timestamp_in_ms()
    assert await graph.batch_upsert_nodes(
        [{"id": app_id, "orgId": org, "name": "Slack", "type": Connectors.SLACK_WORKSPACE.value, "appGroup": "Slack",
          "scope": "team", "isActive": True, "isConfigured": True, "isAuthenticated": True, "authType": "API_TOKEN",
          "createdBy": "it-admin", "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.APPS.value)
    made[CollectionNames.APPS.value] = {app_id}
    processor = DataSourceEntitiesProcessor.__new__(DataSourceEntitiesProcessor)
    processor.data_store_provider = SimpleNamespace(graph_provider=graph)

    assert await processor.app_messages_skipped_from(app_id) is None
    await processor.mark_app_messages_skipped(app_id, skipped=True)
    await processor.lower_app_messages_skipped_from(app_id, 1_700_000_100_000)
    await processor.lower_app_messages_skipped_from(app_id, 1_700_000_000_000)
    doc = await graph.get_document(app_id, CollectionNames.APPS.value)
    assert (doc.get("appMessagesSkipped"), doc.get("appMessagesSkippedFrom")) == (True, 1_700_000_000_000)
    assert await processor.app_messages_skipped_from(app_id) == 1_700_000_000_000

    await processor.mark_app_messages_skipped(app_id, skipped=False)
    doc = await graph.get_document(app_id, CollectionNames.APPS.value)
    assert doc.get("appMessagesSkipped") is None and doc.get("appMessagesSkippedFrom") is None
    assert await processor.app_messages_skipped_from(app_id) is None
