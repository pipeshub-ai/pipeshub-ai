"""The cancelled chat upload sweep: a marker's ids are erased once no write the upload began can still land."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

from app.config.constants.arangodb import CollectionNames
from app.services.chat_attachments.cancelled import (
    PAGE,
    SETTLE_MS,
    ChatCancelledUploadsTask,
    remember_cancelled_upload,
)
from app.services.janitor import registry
from app.services.janitor.settings import RetentionSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import BatchResult, JanitorContext, JanitorTask

if TYPE_CHECKING:
    import pytest

NOW = 1_800_000_000_000
SETTLED = NOW - SETTLE_MS
RECORDS = CollectionNames.RECORDS.value
FILES = CollectionNames.FILES.value
MAPPING = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value


class _Kv:
    def __init__(self, fail_set: bool = False) -> None:
        self.values: dict[str, Any] = {}
        self.fail_set = fail_set

    async def set_config(self, key: str, value: Any, **_kwargs: Any) -> bool:  # noqa: ANN401
        if self.fail_set:
            raise ConnectionError("store down")
        self.values[key] = value
        return True

    async def get_config(self, key: str, default: Any = None, **_kwargs: Any) -> Any:  # noqa: ANN401
        return self.values.get(key, default)

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [key for key in self.values if key.startswith(directory)]

    async def delete_config(self, key: str) -> bool:
        return self.values.pop(key, None) is not None


class _Graph:
    def __init__(self, orgs: tuple[str, ...] = ("o1",)) -> None:
        self.orgs = orgs
        self.nodes: dict[str, dict[str, dict[str, Any]]] = {RECORDS: {}, FILES: {}, MAPPING: {}}
        self.calls: list[tuple[str, str, tuple[str, ...]]] = []

    async def get_all_orgs(self, *, active: bool = True, raise_on_error: bool = False) -> list[dict[str, Any]]:
        return [{"_key": o} for o in self.orgs]

    async def get_document(self, key: str, collection: str) -> dict[str, Any] | None:
        return self.nodes[collection].get(key)

    async def get_records_by_virtual_record_id(self, vrid: str, *, raise_on_error: bool = False) -> list[str]:
        return [k for k, r in self.nodes[RECORDS].items() if r.get("virtualRecordId") == vrid]

    async def delete_nodes_and_edges(self, keys: list[str], collection: str) -> None:
        self.calls.append(("graph", collection, tuple(keys)))
        for key in keys:
            self.nodes[collection].pop(key, None)


class _Blobs:
    def __init__(self, calls: list[tuple[str, str, tuple[str, ...]]], fail: bool = False) -> None:
        self.documents: set[str] = set()
        self.calls = calls
        self.fail = fail

    async def purge_document(self, org_id: str, document_id: str) -> int:
        if self.fail:
            raise ConnectionError("storage down")
        self.calls.append(("blob", "document", (document_id,)))
        present = document_id in self.documents
        self.documents.discard(document_id)
        return int(present)

    async def purge_virtual_record_documents(self, org_id: str, vrid: str) -> int:
        self.calls.append(("blob", "virtual", (vrid,)))
        present = vrid in self.documents
        self.documents.discard(vrid)
        return int(present)


def _ctx(graph: _Graph, kv: _Kv, *, dry_run: bool = False, cursor: dict | None = None,
         attempts: AttemptLedger | None = None) -> JanitorContext:
    return JanitorContext(
        app_container=None, graph_provider=graph, config_service=kv, raw_config_service=kv,
        settings=RetentionSettings.from_config({}, env={}), task=MagicMock(dry_run=dry_run), cursor=cursor or {},
        attempts=attempts if attempts is not None else AttemptLedger(TaskState(), now_ms=NOW), now_ms=NOW,
        logger=MagicMock(),
    )


async def _run_all(task: ChatCancelledUploadsTask, graph: _Graph, kv: _Kv, **kw: Any) -> list[BatchResult]:  # noqa: ANN401
    results, cursor = [], {}
    for _ in range(20):
        result = await task.run_batch(_ctx(graph, kv, cursor=cursor, **kw))
        results.append(result)
        cursor = result.cursor or {}
        if not result.more:
            break
    return results


async def _upload(kv: _Kv, graph: _Graph, blobs: _Blobs, n: int, *, org: str = "o1", at: int = SETTLED) -> None:
    """What a late write left of upload ``n`` after its own undo: its stored documents and its mapping node."""
    await remember_cancelled_upload(kv, org, [f"r{n}"], [(f"doc{n}", f"v{n}")], at)
    blobs.documents |= {f"doc{n}", f"v{n}"}
    graph.nodes[MAPPING][f"v{n}"] = {"_key": f"v{n}"}


def test_is_a_live_janitor_task_listed_for_node() -> None:
    task = ChatCancelledUploadsTask()
    assert isinstance(task, JanitorTask)
    assert task.name == "chatCancelledUploads" and task.default_dry_run is False and task.leased
    assert "chatCancelledUploads" in [t.name for t in registry.default_tasks(MagicMock(), None)]


async def test_the_marker_names_the_uploads_ids_under_its_org() -> None:
    kv = _Kv()
    assert await remember_cancelled_upload(kv, "o1", ["r1", "r1", "r2"], [("doc1", "v1"), ("", "v2")], NOW)
    [(key, marker)] = kv.values.items()
    assert key.startswith("/services/janitor/chatCancelledUploads/uploads/o1/")
    assert marker == {"orgId": "o1", "recordIds": ["r1", "r2"], "documents": [["doc1", "v1"], ["", "v2"]],
                      "createdAt": NOW}


async def test_a_marker_the_store_refuses_is_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    assert await remember_cancelled_upload(_Kv(fail_set=True), "o1", ["r1"], [], NOW) is False
    assert "chat_attachment.cancel_marker_not_saved" in caplog.text


async def test_a_settled_marker_is_erased_bytes_first_then_the_graph_then_the_marker() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1)
    graph.nodes[RECORDS]["r1"] = {"_key": "r1", "orgId": "o1", "connectorName": "ATTACHMENTS", "virtualRecordId": "v1"}
    graph.nodes[FILES]["r1"] = {"_key": "r1"}

    results = await _run_all(ChatCancelledUploadsTask(blobs=blobs), graph, kv)

    assert blobs.documents == set() and graph.nodes == {RECORDS: {}, FILES: {}, MAPPING: {}}
    assert kv.values == {}
    assert graph.calls == [
        ("blob", "document", ("doc1",)), ("blob", "virtual", ("v1",)),
        ("graph", MAPPING, ("v1",)), ("graph", FILES, ("r1",)), ("graph", RECORDS, ("r1",)),
    ]
    assert sum(r.deleted for r in results) == 1 and results[-1].cursor == {}
    again = await _run_all(ChatCancelledUploadsTask(blobs=blobs), graph, kv)
    assert sum(r.deleted for r in again) == 0


async def test_a_marker_younger_than_the_settle_window_waits() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1, at=NOW - SETTLE_MS + 1)
    results = await _run_all(ChatCancelledUploadsTask(blobs=blobs), graph, kv)
    assert len(kv.values) == 1 and blobs.documents == {"doc1", "v1"}
    assert sum(r.deleted for r in results) == 0 and sum(r.processed for r in results) == 1


async def test_a_record_of_another_org_or_source_under_a_marked_id_is_left() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await remember_cancelled_upload(kv, "o1", ["r1", "r2"], [], SETTLED)
    graph.nodes[RECORDS]["r1"] = {"_key": "r1", "orgId": "o2", "connectorName": "ATTACHMENTS"}
    graph.nodes[RECORDS]["r2"] = {"_key": "r2", "orgId": "o1", "connectorName": "KB"}
    await _run_all(ChatCancelledUploadsTask(blobs=blobs), graph, kv)
    assert set(graph.nodes[RECORDS]) == {"r1", "r2"}
    assert kv.values == {}


async def test_documents_another_record_reads_since_are_kept() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1)
    graph.nodes[RECORDS]["other"] = {"_key": "other", "orgId": "o1", "virtualRecordId": "v1"}
    await _run_all(ChatCancelledUploadsTask(blobs=blobs), graph, kv)
    assert blobs.documents == {"v1"} and "v1" in graph.nodes[MAPPING]
    assert "other" in graph.nodes[RECORDS]


async def test_dry_run_counts_and_erases_nothing() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    for n in range(PAGE + 3):
        await _upload(kv, graph, blobs, n)
    results = await _run_all(ChatCancelledUploadsTask(blobs=blobs), graph, kv, dry_run=True)
    assert len(kv.values) == PAGE + 3 and graph.calls == []
    assert sum(r.deleted for r in results) == PAGE + 3 and not results[-1].more


async def test_a_failed_erase_keeps_the_marker_for_a_later_pass() -> None:
    kv, graph = _Kv(), _Graph()
    failing = _Blobs(graph.calls, fail=True)
    await _upload(kv, graph, failing, 1)
    attempts = AttemptLedger(TaskState(), now_ms=NOW)
    results = await _run_all(ChatCancelledUploadsTask(blobs=failing), graph, kv, attempts=attempts)
    assert sum(r.failed for r in results) == 1 and len(kv.values) == 1
    assert "v1" in graph.nodes[MAPPING], "the graph goes last: a failed purge leaves the node a retry finds"

    healthy = _Blobs(graph.calls)
    healthy.documents = set(failing.documents)
    await _run_all(ChatCancelledUploadsTask(blobs=healthy), graph, kv, attempts=attempts)
    assert kv.values == {} and healthy.documents == set()


async def test_one_batch_erases_at_most_a_page_and_goes_on_in_the_same_org() -> None:
    kv, graph = _Kv(), _Graph(orgs=("o1", "o2"))
    blobs = _Blobs(graph.calls)
    for n in range(PAGE + 2):
        await _upload(kv, graph, blobs, n)
    await _upload(kv, graph, blobs, 999, org="o2")

    first = await ChatCancelledUploadsTask(blobs=blobs).run_batch(_ctx(graph, kv))
    assert first.deleted == PAGE and first.more and first.cursor == {"orgs": ["o1", "o2"], "index": 0}

    rest = await _run_all(ChatCancelledUploadsTask(blobs=blobs), graph, kv)
    assert kv.values == {} and blobs.documents == set()
    assert sum(r.deleted for r in rest) == 3
