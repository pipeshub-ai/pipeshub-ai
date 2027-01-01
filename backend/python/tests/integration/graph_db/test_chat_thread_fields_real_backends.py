"""On Neo4j, ArangoDB and PostgreSQL: a chat record's row carries its message node's thread flag, and none for a message saved before it was read.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, PG_CORE_URL (a backend the job names that is
unreachable fails the test).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import OrgContext, bind
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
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


async def test_a_chat_row_carries_whether_it_is_part_of_a_thread(store: tuple[Any, str, str, dict]) -> None:
    graph, org, run, made = store
    reply, top, old = (_message(org, run, name, None) for name in ("reply", "top", "old"))
    reply.in_thread, top.in_thread = True, False
    # A record saved before the flag was read: isReply stays at its default, and that False was never read.
    old.is_reply = False
    await graph.batch_upsert_records([reply, top, old])
    made[CollectionNames.RECORDS.value] = {reply.id, top.id, old.id}
    rows = {r["_key"]: r for r in await graph.get_record_query_rows(
        org, admitted=AdmittedIds.for_system_job(org, [reply.id, top.id, old.id]), pushdown=Pushdown())}
    assert (rows[reply.id].get("message") or {}).get("inThread") is True
    assert (rows[top.id].get("message") or {}).get("inThread") is False
    assert (rows[old.id].get("message") or {}).get("inThread") is None


async def test_a_chat_row_carries_its_flags_and_a_save_that_did_not_decide_them_keeps_them(store: tuple[Any, str, str, dict]) -> None:
    from app.config.constants.arangodb import (
        Connectors,
        OriginTypes,
        ProgressStatus,
        RecordRelations,
    )
    from app.models.entities import FileRecord, RecordType
    graph, org, run, made = store
    flagged = _message(org, run, "flagged", None)
    flagged.has_attachments, flagged.has_links, flagged.has_edits = True, False, True
    older = _message(org, run, "older", None)
    file = FileRecord(id=f"{run}-file", org_id=org, record_name="f.pdf", record_type=RecordType.FILE, external_record_id="ext-f",
                      version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.SLACK_WORKSPACE, connector_id=f"{run}-slack",
                      is_file=True, indexing_status=ProgressStatus.COMPLETED.value)
    await graph.batch_upsert_records([flagged, older, file])
    made[CollectionNames.RECORDS.value] = {flagged.id, older.id, file.id}
    await graph.create_record_relation(older.id, file.id, RecordRelations.ATTACHMENT.value)
    # An older writer's save of the same record: it decides no flag.
    await graph.batch_upsert_records([_message(org, run, "flagged", None)])

    rows = {r["_key"]: r for r in await graph.get_record_query_rows(
        org, admitted=AdmittedIds.for_system_job(org, [flagged.id, older.id]), pushdown=Pushdown())}
    kept = rows[flagged.id].get("message") or {}
    assert (kept.get("hasAttachments"), kept.get("hasLinks"), kept.get("hasEdits")) == (True, False, True)
    assert not rows[flagged.id].get("attachedFile")
    assert (rows[older.id].get("message") or {}).get("hasAttachments") is None
    assert rows[older.id].get("attachedFile") is True


async def test_only_a_chat_row_reads_its_attached_file(store: tuple[Any, str, str, dict]) -> None:
    from app.config.constants.arangodb import (
        Connectors,
        OriginTypes,
        ProgressStatus,
        RecordRelations,
    )
    from app.models.entities import FileRecord, MailRecord, RecordType
    graph, org, run, made = store
    mail = MailRecord(id=f"{run}-mail", org_id=org, record_name="Plan", record_type=RecordType.MAIL, external_record_id=f"ext-{run}-mail",
                      version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_MAIL, connector_id=f"{run}-mail-app",
                      indexing_status=ProgressStatus.COMPLETED.value)
    file = FileRecord(id=f"{run}-mail-file", org_id=org, record_name="plan.pdf", record_type=RecordType.FILE, external_record_id=f"ext-{run}-mf",
                      version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_MAIL, connector_id=f"{run}-mail-app",
                      is_file=True, indexing_status=ProgressStatus.COMPLETED.value)
    await graph.batch_upsert_records([mail, file])
    made[CollectionNames.RECORDS.value] = {mail.id, file.id}
    made[CollectionNames.MAILS.value] = {mail.id}
    await graph.create_record_relation(mail.id, file.id, RecordRelations.ATTACHMENT.value)

    rows = {r["_key"]: r for r in await graph.get_record_query_rows(
        org, admitted=AdmittedIds.for_system_job(org, [mail.id]), pushdown=Pushdown())}
    # has_file's fallback is a chat record's: a mail's attached file is its has_attachment.
    assert rows[mail.id].get("attachedFile") is False


async def test_an_attached_file_whose_deleted_flag_is_no_boolean_is_live(store: tuple[Any, str, str, dict]) -> None:
    from app.config.constants.arangodb import (
        Connectors,
        OriginTypes,
        ProgressStatus,
        RecordRelations,
    )
    from app.models.entities import FileRecord, RecordType
    from app.modules.retrieval.record_query.evaluate import field_value
    graph, org, run, made = store
    older = _message(org, run, "older-string-flag", None)
    file = FileRecord(id=f"{run}-sfile", org_id=org, record_name="s.pdf", record_type=RecordType.FILE, external_record_id=f"ext-{run}-sf",
                      version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.SLACK_WORKSPACE, connector_id=f"{run}-slack",
                      is_file=True, indexing_status=ProgressStatus.COMPLETED.value)
    await graph.batch_upsert_records([older, file])
    made[CollectionNames.RECORDS.value] = {older.id, file.id}
    await graph.create_record_relation(older.id, file.id, RecordRelations.ATTACHMENT.value)
    # Live under the shared record visibility rule: only a stored true is deleted. The provider's writes validate the
    # records schema (a boolean), so the value goes in raw, as an older or outside writer left it.
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query("MATCH (r:Record {id: $id}) SET r.isDeleted = 'false'", parameters={"id": file.id})
    elif isinstance(graph, ArangoHTTPProvider):
        # ArangoDB's collection schema refuses such a value on every write, so no record can hold one there.
        with pytest.raises(Exception, match="schema"):
            await graph.update_node(file.id, CollectionNames.RECORDS.value, {"isDeleted": "false"})
        return
    else:
        with bind(OrgContext(org, None, "job", "job:test", "t")):
            await graph._db.run(lambda tx: tx.execute(
                "UPDATE graph.nodes SET doc = jsonb_set(doc, '{isDeleted}', '\"false\"'::jsonb) WHERE org_id = $1 AND coll = 'records' AND id = $2",
                org, file.id), write=True)

    rows = {r["_key"]: r for r in await graph.get_record_query_rows(
        org, admitted=AdmittedIds.for_system_job(org, [older.id]), pushdown=Pushdown())}
    assert rows[older.id].get("attachedFile") is True
    assert field_value(rows[older.id], "has_file") == "TRUE"
