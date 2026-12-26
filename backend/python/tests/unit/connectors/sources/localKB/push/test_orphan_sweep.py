"""The push orphan sweep: which push documents it removes, which it keeps, and how its cursor walks orgs and KBs."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.connectors.sources.localKB.push.orphan_sweep import PushOrphanSweep
from app.core import org_context
from app.services.janitor.settings import HOUR_MS, RetentionSettings, TaskSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import BatchResult, JanitorContext, JanitorTask
from app.services.storage_documents import (
    ConnectorDocument,
    StorageDocumentInfo,
    StorageUploadError,
)

NOW = 1_800_000_000_000
OLD = NOW - 25 * HOUR_MS
YOUNG = NOW - 2 * HOUR_MS


class _Graph:
    def __init__(self, orgs: dict[str, list[dict]] | None = None, records: dict[str, dict] | None = None) -> None:
        self.orgs = orgs if orgs is not None else {"o1": [{"_key": "kb1", "type": "KB"}]}
        self.records = records or {}
        self.record_reads: list[list[str]] = []
        self.app_reads: list[tuple[str, str | None]] = []

    async def get_all_orgs(self, *, active: bool = True, is_external: bool = False, raise_on_error: bool = False, **_: object) -> list[dict]:
        assert raise_on_error and not active
        return [] if is_external else [{"_key": o} for o in self.orgs]

    async def get_org_apps(self, org_id: str, *, active_only: bool = True, app_type: str | None = None, raise_on_error: bool = False, **_: object) -> list[dict]:
        assert raise_on_error and not active_only and app_type == "KB"
        bound = org_context.peek()
        self.app_reads.append((org_id, bound.org_id if bound else None))
        return list(self.orgs.get(org_id, []))

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list, return_fields: list | None = None, *, raise_on_error: bool = False, **_: object) -> list[dict]:
        assert collection == "records" and field == "id" and raise_on_error
        self.record_reads.append(list(values))
        return [{"id": v, "externalRecordId": self.records[v].get("externalRecordId")} for v in values if v in self.records]


def _push_doc(doc_id: str, key: str, kb: str = "kb1", *, created: int = OLD, **tags: str) -> ConnectorDocument:
    return ConnectorDocument(
        document_id=doc_id, document_name=key, document_path=f"o1/PipesHub/PipesHub/KnowledgeBase/push/{kb}",
        created_at=created, tags={"connectorId": kb, "pushRecordKey": key, "contentRev": "r1", **tags},
    )


def _info(doc: ConnectorDocument, *, deleted: bool = False) -> StorageDocumentInfo:
    return StorageDocumentInfo(
        document_id=doc.document_id, is_deleted=deleted, awaiting_direct_upload=False, declared_size=1, fingerprint=None,
        trusted=False, object_size=None, object_etag=None, object_unverifiable=False, reason=None, is_artifact_set=False,
        tags=dict(doc.tags),
    )


class _Storage:
    def __init__(self, docs: dict[tuple[str, str], list[ConnectorDocument]] | None = None) -> None:
        self.docs = docs or {}
        self.infos: dict[str, StorageDocumentInfo | None] = {}
        self.pages: list[tuple[str, str, str | None, str | None]] = []
        self.fail_listing: set[str] = set()

    async def page_connector_documents(self, org_id: str, kb_id: str, *, path: str | None, after: str | None, limit: int) -> tuple[list[ConnectorDocument], str | None]:
        self.pages.append((org_id, kb_id, path, after))
        if kb_id in self.fail_listing:
            raise StorageUploadError("the storage service answered 503", status=503)
        rows = sorted(self.docs.get((org_id, kb_id), []), key=lambda d: d.document_id)
        rows = [d for d in rows if after is None or d.document_id > after][:limit]
        return rows, rows[-1].document_id if len(rows) == limit else None

    async def info_many(self, org_id: str, ids: list[str], *, verify: bool = False) -> dict[str, StorageDocumentInfo | None]:
        everything = {d.document_id: d for docs in self.docs.values() for d in docs}
        return {i: self.infos[i] if i in self.infos else _info(everything[i]) for i in ids}


class _Producer:
    def __init__(self, accept: bool = True) -> None:
        self.sent: list[tuple[str, list[tuple[str | None, dict]]]] = []
        self.accept = accept

    async def send_messages(self, topic: str, messages: list[tuple[str | None, dict]]) -> list[bool]:
        self.sent.append((topic, messages))
        return [self.accept] * len(messages)


def _ctx(graph: _Graph, *, dry_run: bool = False, cursor: dict | None = None, ledger: AttemptLedger | None = None,
         env: dict[str, str] | None = None) -> JanitorContext:
    return JanitorContext(
        app_container=MagicMock(), graph_provider=graph, config_service=MagicMock(), raw_config_service=MagicMock(),
        settings=RetentionSettings.from_config({}, env=env or {}), task=TaskSettings(enabled=True, dry_run=dry_run),
        cursor=dict(cursor or {}), attempts=ledger if ledger is not None else AttemptLedger(TaskState(), now_ms=NOW),
        now_ms=NOW, logger=MagicMock(),
    )


def _published(producer: _Producer) -> list[str]:
    return [d for _, messages in producer.sent for _, event in messages for d in event["payload"]["documentIds"]]


async def _run_all(task: PushOrphanSweep, graph: _Graph) -> tuple[list[BatchResult], list[dict]]:
    """Batches until the task reports no more, carrying the cursor as the runner does."""
    cursor: dict = {}
    results, cursors = [], []
    ledger = AttemptLedger(TaskState(), now_ms=NOW)
    for _ in range(50):
        result = await task.run_batch(_ctx(graph, cursor=cursor, ledger=ledger))
        results.append(result)
        cursor = result.cursor if result.cursor is not None else cursor
        cursors.append(cursor)
        if not result.more:
            return results, cursors
    raise AssertionError("the sweep did not finish")


def test_it_is_a_dry_run_janitor_task_reading_the_upload_window() -> None:
    task = PushOrphanSweep()
    assert isinstance(task, JanitorTask)
    assert (task.name, task.default_dry_run, task.leased, task.setting_keys) == ("pushOrphans", True, True, ("abandonedUploadHours",))


async def test_removes_a_document_whose_record_is_missing_or_names_another() -> None:
    gone, replaced, current = _push_doc("d1", "k1"), _push_doc("d2", "k2"), _push_doc("d3", "k2")
    storage = _Storage({("o1", "kb1"): [gone, replaced, current]})
    graph = _Graph(records={"k2": {"externalRecordId": "d3"}})
    producer = _Producer()

    result = await PushOrphanSweep(storage=storage, producer=producer).run_batch(_ctx(graph))

    assert (result.processed, result.deleted, result.failed) == (3, 2, 0)
    assert sorted(_published(producer)) == ["d1", "d2"]
    topic, messages = producer.sent[0]
    assert topic == "record-events"
    key, event = messages[0]
    assert key == "kb1" and event["eventType"] == "deleteStoredDocuments"
    assert event["payload"]["orgId"] == "o1" and event["payload"]["connectorId"] == "kb1"
    assert storage.pages == [("o1", "kb1", "PipesHub/KnowledgeBase/push/kb1", None)]
    assert graph.record_reads == [["k1", "k2"]]


async def test_keeps_a_document_its_record_names_even_when_the_record_is_trashed() -> None:
    storage = _Storage({("o1", "kb1"): [_push_doc("d1", "k1")]})
    graph = _Graph(records={"k1": {"externalRecordId": "d1", "isDeleted": True}})
    producer = _Producer()

    result = await PushOrphanSweep(storage=storage, producer=producer).run_batch(_ctx(graph))

    assert (result.processed, result.deleted) == (1, 0)
    assert producer.sent == []


async def test_keeps_documents_younger_than_the_window_and_honours_the_test_override() -> None:
    storage = _Storage({("o1", "kb1"): [_push_doc("d1", "k1", created=YOUNG)]})
    producer = _Producer()
    task = PushOrphanSweep(storage=storage, producer=producer)

    assert (await task.run_batch(_ctx(_Graph()))).deleted == 0
    assert producer.sent == []
    shortened = await task.run_batch(_ctx(_Graph(), env={"DATA_RETENTION_ABANDONED_UPLOAD_SECONDS": "60"}))
    assert shortened.deleted == 1 and _published(producer) == ["d1"]


@pytest.mark.parametrize("doc", [
    _push_doc("d1", "k1", connectorId="kb-other"),
    _push_doc("d1", "k1", pushRecordKey="k9"),
    ConnectorDocument(document_id="d1", document_name="k1", document_path=None, created_at=OLD, tags={"connectorId": "kb1"}),
    ConnectorDocument(document_id="d1", document_name="k1", document_path=None, created_at=None, tags={"connectorId": "kb1", "pushRecordKey": "k1"}),
])
async def test_keeps_documents_without_both_push_tags_or_a_creation_time(doc: ConnectorDocument) -> None:
    graph = _Graph()
    producer = _Producer()

    result = await PushOrphanSweep(storage=_Storage({("o1", "kb1"): [doc]}), producer=producer).run_batch(_ctx(graph))

    assert result.deleted == 0 and producer.sent == []
    assert graph.record_reads == []


@pytest.mark.parametrize("reread", ["missing", "deleted", "retagged"])
async def test_keeps_a_document_the_storage_reread_no_longer_shows_as_ours(reread: str) -> None:
    doc = _push_doc("d1", "k1")
    storage = _Storage({("o1", "kb1"): [doc]})
    storage.infos["d1"] = {
        "missing": None,
        "deleted": _info(doc, deleted=True),
        "retagged": _info(_push_doc("d1", "k1", pushRecordKey="k2")),
    }[reread]
    producer = _Producer()

    result = await PushOrphanSweep(storage=storage, producer=producer).run_batch(_ctx(_Graph()))

    assert result.deleted == 0 and producer.sent == []


async def test_dry_run_counts_and_logs_but_publishes_nothing() -> None:
    storage = _Storage({("o1", "kb1"): [_push_doc("d1", "k1")]})
    producer = _Producer()
    ctx = _ctx(_Graph(), dry_run=True)

    result = await PushOrphanSweep(storage=storage, producer=producer).run_batch(ctx)

    assert result.deleted == 1 and producer.sent == []
    assert "d1" in str(ctx.logger.info.call_args)


async def test_walks_every_page_of_every_kb_of_every_org_then_finishes() -> None:
    graph = _Graph(orgs={
        "o2": [{"_key": "kb3", "type": "KB"}],
        "o1": [{"_key": "kb2", "type": "KB"}, {"_key": "kb1", "type": "KB"}, {"_key": "kbx", "type": "KB", "status": "DELETING"}],
        "o3": [],
    })
    storage = _Storage({
        ("o1", "kb1"): [_push_doc(f"d{i}", f"k{i}") for i in range(5)],
        ("o1", "kb2"): [_push_doc("e1", "k1", "kb2")],
        ("o1", "kbx"): [_push_doc("x1", "k1", "kbx")],
        ("o2", "kb3"): [_push_doc("f1", "k1", "kb3")],
    })
    producer = _Producer()

    results, cursors = await _run_all(PushOrphanSweep(storage=storage, producer=producer, page_size=2), graph)

    assert [(o, kb, after) for o, kb, _, after in storage.pages] == [
        ("o1", "kb1", None), ("o1", "kb1", "d1"), ("o1", "kb1", "d3"), ("o1", "kb2", None), ("o2", "kb3", None),
    ]
    assert sum(r.deleted for r in results) == 7
    assert "x1" not in _published(producer)
    assert cursors[0] == {"orgId": "o1", "kbId": "kb1", "after": "d1"}
    assert cursors[-1] == {} and not results[-1].more
    assert all(r.more for r in results[:-1])
    assert ("o1", "o1") in graph.app_reads


async def test_a_second_run_with_nothing_left_deletes_nothing() -> None:
    storage = _Storage({("o1", "kb1"): [_push_doc("d1", "k1")]})
    graph = _Graph(records={"k1": {"externalRecordId": "d1"}})
    producer = _Producer()

    first, _ = await _run_all(PushOrphanSweep(storage=storage, producer=producer), graph)
    second, _ = await _run_all(PushOrphanSweep(storage=storage, producer=producer), graph)

    assert sum(r.deleted for r in first + second) == 0 and producer.sent == []


async def test_resumes_from_a_cursor_whose_org_or_kb_is_gone() -> None:
    graph = _Graph(orgs={"o1": [{"_key": "kb1", "type": "KB"}], "o3": [{"_key": "kb9", "type": "KB"}]})
    storage = _Storage()
    task = PushOrphanSweep(storage=storage, producer=_Producer())

    await task.run_batch(_ctx(graph, cursor={"orgId": "o2", "kbId": "kb5", "after": "z"}))
    await task.run_batch(_ctx(graph, cursor={"orgId": "o1", "kbId": "kb0", "after": "z"}))
    done = await task.run_batch(_ctx(graph, cursor={"orgId": "o9"}))

    assert [(o, kb, after) for o, kb, _, after in storage.pages] == [("o3", "kb9", None), ("o1", "kb1", None)]
    assert done.cursor == {} and not done.more


async def test_a_failing_kb_raises_until_its_attempts_run_out_then_is_skipped() -> None:
    graph = _Graph(orgs={"o1": [{"_key": "kb1", "type": "KB"}, {"_key": "kb2", "type": "KB"}]})
    storage = _Storage({("o1", "kb2"): [_push_doc("e1", "k1", "kb2")]})
    storage.fail_listing.add("kb1")
    producer = _Producer()
    task = PushOrphanSweep(storage=storage, producer=producer)
    ledger = AttemptLedger(TaskState(), now_ms=NOW)

    for _ in range(4):
        with pytest.raises(StorageUploadError):
            await task.run_batch(_ctx(graph, ledger=ledger))
    gave_up = await task.run_batch(_ctx(graph, ledger=ledger))
    assert gave_up.failed == 1 and gave_up.cursor == {"orgId": "o1", "kbId": "kb2"}
    skipped = await task.run_batch(_ctx(graph, ledger=ledger))
    assert skipped.skipped == 1 and skipped.cursor == {"orgId": "o1", "kbId": "kb2"}
    nxt = await task.run_batch(_ctx(graph, cursor=skipped.cursor, ledger=ledger))
    assert nxt.deleted == 1 and _published(producer) == ["e1"]


async def test_a_refused_publish_fails_the_batch_so_it_is_retried() -> None:
    storage = _Storage({("o1", "kb1"): [_push_doc("d1", "k1")]})

    with pytest.raises(RuntimeError, match="refused 1 of 1"):
        await PushOrphanSweep(storage=storage, producer=_Producer(accept=False)).run_batch(_ctx(_Graph()))


async def test_without_a_producer_the_batch_fails_rather_than_counting_a_delete() -> None:
    storage = _Storage({("o1", "kb1"): [_push_doc("d1", "k1")]})
    ctx = _ctx(_Graph())
    ctx.app_container.messaging_producer = None

    with pytest.raises(RuntimeError, match="producer"):
        await PushOrphanSweep(storage=storage).run_batch(ctx)
