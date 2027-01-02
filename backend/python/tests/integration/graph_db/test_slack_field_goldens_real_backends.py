"""Goldens for the Slack chat fields on Neo4j, ArangoDB and PostgreSQL: one small workspace, read from the store into
rows, and each field's buckets, its not-known bucket included, pinned.

The workspace holds every value of each field and a record each field cannot judge: a channel stored before its kind and
sharing were read, records saved before the flags and the thread flag existed (one with an attached file, one without, both
with isReply false), and a chat record
with no message node.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, PG_CORE_URL (a backend the job names that is
unreachable fails the test).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
    RecordRelations,
)
from app.models.entities import FileRecord, Record, RecordType
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.evaluate import (
    groups,
    may_be_in_another_group,
    tally,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import Pushdown
from tests.integration.graph_db.test_chat_channel_fields_real_backends import (
    _channel,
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
    "channel_type": {"PUBLIC": 1, "PRIVATE": 1, "DM": 1, UNKNOWN: 3},
    "shared_channel": {"NONE": 2, "EXTERNAL": 1, UNKNOWN: 3},
    "in_thread": {"TRUE": 1, "FALSE": 2, UNKNOWN: 3},
    "has_file": {"TRUE": 2, "FALSE": 2, UNKNOWN: 2},
    "has_link": {"TRUE": 1, "FALSE": 2, UNKNOWN: 3},
    "edited": {"TRUE": 1, "FALSE": 2, UNKNOWN: 3},
}


async def _workspace(graph: Any, org: str, run: str, made: dict) -> list[dict[str, Any]]:  # noqa: ANN401
    channels = {
        "pub": _channel(org, run, "pub", channel_type="PUBLIC", channel_sharing="NONE"),
        "ext": _channel(org, run, "ext", channel_type="PRIVATE", channel_sharing="EXTERNAL"),
        "dm": _channel(org, run, "dm", channel_type="DM", channel_sharing="NONE"),
        "old": _channel(org, run, "old"),
    }
    await graph.batch_upsert_record_groups(list(channels.values()))
    made[CollectionNames.RECORD_GROUPS.value] = {c.id for c in channels.values()}

    def message(name: str, channel: str, *, reply: bool = False, flags: tuple[bool, bool, bool] | None = None) -> Any:  # noqa: ANN401
        record = _message(org, run, name, channels[channel].id)
        record.is_reply = reply
        if flags is not None:
            # A save since the fields existed writes the thread flag with the others; an older one left isReply false.
            record.has_attachments, record.has_links, record.has_edits = flags
            record.in_thread = reply
        return record

    records = [
        message("m1", "pub", flags=(True, False, False)),
        message("m2", "ext", reply=True, flags=(False, True, True)),
        message("m3", "dm", flags=(False, False, False)),
        message("m4", "old"),     # saved before the flags; has an attached file
        message("m5", "old"),     # saved before the flags; no attached file
    ]
    # A chat record with no message node: nothing about it can be judged but its type.
    bare = Record(id=f"{run}-m6", org_id=org, record_name="m6", record_type=RecordType.MESSAGE, external_record_id="ext-m6", version=1,
                  origin=OriginTypes.CONNECTOR, connector_name=Connectors.SLACK_WORKSPACE, connector_id=f"{run}-slack",
                  indexing_status=ProgressStatus.COMPLETED.value)
    file = FileRecord(id=f"{run}-file", org_id=org, record_name="f.pdf", record_type=RecordType.FILE, external_record_id="ext-f",
                      version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.SLACK_WORKSPACE, connector_id=f"{run}-slack",
                      is_file=True, indexing_status=ProgressStatus.COMPLETED.value)
    await graph.batch_upsert_records([*records, file])
    doc = bare.to_arango_base_record()
    doc["id"] = doc.pop("_key", bare.id)
    await graph.batch_upsert_nodes([doc], collection=CollectionNames.RECORDS.value)
    ids = [r.id for r in records] + [bare.id]
    made[CollectionNames.RECORDS.value] = {*ids, file.id}
    await graph.create_record_relation(f"{run}-m4", file.id, RecordRelations.ATTACHMENT.value)
    return await graph.get_record_query_rows(org, admitted=AdmittedIds.for_system_job(org, ids), pushdown=Pushdown())


def _buckets(field: str, rows: list[dict[str, Any]]) -> dict[str, int]:
    query = RecordQuery.model_validate({"group_by": {"field": field}})
    out = {g.label: g.count for g in groups(query, rows)}
    out[UNKNOWN] = sum(may_be_in_another_group(query, r) for r in rows)
    return out


async def test_each_slack_field_reads_its_golden_buckets(store: tuple[Any, str, str, dict]) -> None:
    graph, org, run, made = store
    rows = await _workspace(graph, org, run, made)
    assert len(rows) == 6
    assert {field: _buckets(field, rows) for field in GOLDENS} == GOLDENS


async def test_a_filter_on_each_field_counts_its_matches_and_its_not_known(store: tuple[Any, str, str, dict]) -> None:
    graph, org, run, made = store
    rows = await _workspace(graph, org, run, made)
    for field, golden in GOLDENS.items():
        for value, count in golden.items():
            if value == UNKNOWN:
                continue
            out = tally(RecordQuery.model_validate({"where": [{"field": field, "in": [value]}]}), rows)
            assert (len(out.matched), out.unjudged) == (count, golden[UNKNOWN]), (field, value)
