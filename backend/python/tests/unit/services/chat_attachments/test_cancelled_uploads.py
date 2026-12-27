"""The unfinished chat upload sweep: a write-ahead marker's ids are erased until two passes a settle window apart find
nothing left, and records a message carries are never touched."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.chat_attachments.abandoned import CarriedLookupError
from app.services.chat_attachments.cancelled import (
    MARKER_EXPIRY_MS,
    PAGE,
    SETTLE_MS,
    ChatCancelledUploadsTask,
    UploadMarkerError,
    begin_upload,
)
from app.services.janitor import registry
from app.services.janitor.settings import RetentionSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import BatchResult, JanitorContext, JanitorTask

if TYPE_CHECKING:
    from collections.abc import Iterable

NOW = 1_800_000_000_000
SETTLED = NOW - SETTLE_MS
HOUR_MS = 3600 * 1000
RECORDS = CollectionNames.RECORDS.value
FILES = CollectionNames.FILES.value
MAPPING = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value


class _Kv:
    def __init__(self, *, fail_set: bool = False, fail_delete: bool = False) -> None:
        self.values: dict[str, Any] = {}
        self.fail_set = fail_set
        self.fail_delete = fail_delete

    async def set_config(self, key: str, value: Any, **_kwargs: Any) -> bool:  # noqa: ANN401
        if self.fail_set:
            raise ConnectionError("store down")
        self.values[key] = _copy(value)
        return True

    async def update_config(self, key: str, mutate: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        # Through set_config, so a test that makes the store fail sees the marker write fail too.
        return await self.set_config(key, mutate(await self.get_config(key)), **kwargs)

    async def get_config(self, key: str, default: Any = None, **_kwargs: Any) -> Any:  # noqa: ANN401
        return _copy(self.values.get(key, default))

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [key for key in self.values if key.startswith(directory)]

    async def delete_config(self, key: str) -> bool:
        if self.fail_delete:
            raise ConnectionError("store down")
        return self.values.pop(key, None) is not None


def _copy(value: Any) -> Any:  # noqa: ANN401 - a store hands back its own copy, as Redis or etcd would
    import copy

    return copy.deepcopy(value)


class _Graph:
    def __init__(self, orgs: tuple[str, ...] = ("o1",)) -> None:
        self.orgs = orgs
        self.nodes: dict[str, dict[str, dict[str, Any]]] = {RECORDS: {}, FILES: {}, MAPPING: {}}
        self.calls: list[tuple[str, str, tuple[str, ...]]] = []
        self.reads_fail = False

    async def get_all_orgs(self, *, active: bool = True, raise_on_error: bool = False) -> list[dict[str, Any]]:
        return [{"_key": o} for o in self.orgs]

    async def get_document(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict[str, Any] | None:
        # As the ArangoDB and PostgreSQL providers do: a failed read answers None unless the caller asks it to raise.
        if self.reads_fail:
            if raise_on_error:
                raise ConnectionError("graph down")
            return None
        return self.nodes[collection].get(key)

    async def get_records_by_virtual_record_id(self, vrid: str, *, raise_on_error: bool = False) -> list[str]:
        return [k for k, r in self.nodes[RECORDS].items() if r.get("virtualRecordId") == vrid]

    async def delete_nodes_and_edges(self, keys: list[str], collection: str) -> None:
        self.calls.append(("graph", collection, tuple(keys)))
        for key in keys:
            self.nodes[collection].pop(key, None)

    def attachment(self, n: int, org: str = "o1") -> None:
        self.nodes[RECORDS][f"r{n}"] = {
            "_key": f"r{n}", "orgId": org, "connectorName": "ATTACHMENTS", "virtualRecordId": f"v{n}",
        }
        self.nodes[FILES][f"r{n}"] = {"_key": f"r{n}"}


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


class _Carried:
    """Which uploads a message carries, as Node answers it."""

    def __init__(self, carried: Iterable[str] = (), *, down: bool = False) -> None:
        self.carried = set(carried)
        self.down = down
        self.asked: list[list[str]] = []
        self.told: dict[str, str] = {}

    async def __call__(self, org_id: str, record_ids: list[str], uploaders: dict[str, str] | None = None) -> set[str]:
        self.asked.append(record_ids)
        self.told.update(uploaders or {})
        if self.down:
            raise CarriedLookupError("status 503")
        return self.carried & set(record_ids)


def _ctx(graph: _Graph, kv: _Kv, *, now: int = NOW, dry_run: bool = False, cursor: dict | None = None,
         attempts: AttemptLedger | None = None, retention: dict | None = None) -> JanitorContext:
    return JanitorContext(
        app_container=None, graph_provider=graph, config_service=kv, raw_config_service=kv,
        settings=RetentionSettings.from_config(retention or {}, env={}), task=MagicMock(dry_run=dry_run), cursor=cursor or {},
        attempts=attempts if attempts is not None else AttemptLedger(TaskState(), now_ms=now), now_ms=now,
        logger=MagicMock(),
    )


def _task(blobs: _Blobs, carried: _Carried | None = None) -> ChatCancelledUploadsTask:
    return ChatCancelledUploadsTask(blobs=blobs, carried=carried or _Carried())


async def _pass(task: ChatCancelledUploadsTask, graph: _Graph, kv: _Kv, **kw: Any) -> list[BatchResult]:  # noqa: ANN401
    results, cursor = [], {}
    for _ in range(20):
        result = await task.run_batch(_ctx(graph, kv, cursor=cursor, **kw))
        results.append(result)
        cursor = result.cursor or {}
        if not result.more:
            break
    return results


async def _settle(task: ChatCancelledUploadsTask, graph: _Graph, kv: _Kv, start: int = NOW) -> int:
    """Passes a settle window apart until the marker store is empty; how many it took."""
    for n in range(10):
        await _pass(task, graph, kv, now=start + n * SETTLE_MS)
        if not kv.values:
            return n + 1
    raise AssertionError("the markers never settled")


async def _upload(kv: _Kv, graph: _Graph, blobs: _Blobs, n: int, *, org: str = "o1", at: int = SETTLED) -> None:
    """What a late write left of upload ``n`` after its own undo: its stored documents and its mapping node."""
    marker = await begin_upload(kv, org, [(f"r{n}", f"v{n}")], at)
    await marker.stored(f"r{n}", f"doc{n}")
    blobs.documents |= {f"doc{n}", f"v{n}"}
    graph.nodes[MAPPING][f"v{n}"] = {"_key": f"v{n}"}


def test_is_a_live_janitor_task_listed_for_node() -> None:
    task = ChatCancelledUploadsTask()
    assert isinstance(task, JanitorTask)
    assert task.name == "chatCancelledUploads" and task.default_dry_run is False and task.leased
    assert "chatCancelledUploads" in [t.name for t in registry.default_tasks(MagicMock(), None)]


async def test_the_marker_names_the_uploads_ids_before_any_write_and_each_document_once_stored() -> None:
    kv = _Kv()
    marker = await begin_upload(kv, "o1", [("r1", "v1"), ("r2", "v2")], NOW)
    [(key, value)] = kv.values.items()
    assert key.startswith("/services/janitor/chatCancelledUploads/uploads/o1/")
    assert value == {"orgId": "o1", "uploads": [["r1", "v1", ""], ["r2", "v2", ""]], "createdAt": NOW}

    await marker.stored("r2", "doc2")
    assert kv.values[key]["uploads"] == [["r1", "v1", ""], ["r2", "v2", "doc2"]]

    await marker.finish()
    assert kv.values == {}


async def test_a_marker_the_store_refuses_raises(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(UploadMarkerError):
        await begin_upload(_Kv(fail_set=True), "o1", [("r1", "v1")], NOW)
    assert "chat_attachment.upload_marker_not_saved" in caplog.text


async def test_a_failed_marker_delete_is_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    kv = _Kv(fail_delete=True)
    marker = await begin_upload(kv, "o1", [("r1", "v1")], NOW)
    await marker.finish()
    assert len(kv.values) == 1 and "chat_attachment.upload_marker_not_dropped" in caplog.text


async def test_a_settled_marker_is_erased_bytes_first_then_the_graph_and_dropped_after_two_clean_passes() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1)
    graph.nodes[FILES]["r1"] = {"_key": "r1"}  # the rollback's RECORDS delete went through, its FILES delete failed
    task = _task(blobs)

    first = await _pass(task, graph, kv)
    assert blobs.documents == set() and graph.nodes == {RECORDS: {}, FILES: {}, MAPPING: {}}
    assert graph.calls == [
        ("blob", "document", ("doc1",)), ("blob", "virtual", ("v1",)), ("graph", MAPPING, ("v1",)),
        ("graph", FILES, ("r1",)),
    ]
    assert len(kv.values) == 1, "a pass that erased something proves nothing about a write still to land"
    assert sum(r.deleted for r in first) == 0

    await _pass(task, graph, kv, now=NOW + SETTLE_MS // 2)
    [marker] = kv.values.values()
    assert marker["cleanAt"] == NOW + SETTLE_MS // 2
    await _pass(task, graph, kv, now=NOW + SETTLE_MS)
    assert len(kv.values) == 1, "the second clean pass came less than a settle window after the first"
    last = await _pass(task, graph, kv, now=NOW + SETTLE_MS // 2 + SETTLE_MS)
    assert kv.values == {} and sum(r.deleted for r in last) == 1


async def test_a_commit_that_lands_after_a_clean_pass_is_erased_and_only_then_is_the_marker_dropped() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1)
    task = _task(blobs)
    await _pass(task, graph, kv)
    await _pass(task, graph, kv, now=NOW + 1)
    assert "cleanAt" in next(iter(kv.values.values()))

    # The store commits a write the upload's cancel gave up on, after the janitor found nothing.
    blobs.documents.add("v1")
    graph.nodes[MAPPING]["v1"] = {"_key": "v1"}
    await _pass(task, graph, kv, now=NOW + SETTLE_MS + 1)
    assert blobs.documents == set() and graph.nodes[MAPPING] == {}
    [marker] = kv.values.values()
    assert "cleanAt" not in marker, "a pass that found something starts the two clean passes over"

    assert await _settle(task, graph, kv, start=NOW + 2 * SETTLE_MS + 1) == 2


async def test_a_marker_younger_than_the_settle_window_waits() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1, at=NOW - SETTLE_MS + 1)
    results = await _pass(_task(blobs), graph, kv)
    assert len(kv.values) == 1 and blobs.documents == {"doc1", "v1"} and graph.calls == []
    assert sum(r.processed for r in results) == 1


async def test_records_a_message_carries_are_left_and_the_marker_dropped() -> None:
    """An upload that answered, but whose marker delete failed: its records are in use."""
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1)
    graph.attachment(1)
    graph.nodes[RECORDS]["r1"]["uploaderUserId"] = "user-a"
    carried = _Carried({"r1"})

    assert await _settle(_task(blobs, carried), graph, kv) == 2
    assert carried.told == {"r1": "user-a"}
    assert "r1" in graph.nodes[RECORDS] and "r1" in graph.nodes[FILES] and "v1" in graph.nodes[MAPPING]
    assert blobs.documents == {"doc1", "v1"} and graph.calls == []
    assert carried.asked and all(ids == ["r1"] for ids in carried.asked)


async def test_a_record_no_message_carries_waits_until_nobody_could_send_it_then_is_erased() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1)
    graph.attachment(1)
    task = _task(blobs)

    for n in range(3):
        await _pass(task, graph, kv, now=NOW + n * SETTLE_MS)
    assert "r1" in graph.nodes[RECORDS] and blobs.documents == {"doc1", "v1"}
    assert "cleanAt" not in next(iter(kv.values.values())), "a record a client may still send is not settled"

    unsendable = SETTLED + 24 * HOUR_MS
    await _pass(task, graph, kv, now=unsendable)
    assert graph.nodes == {RECORDS: {}, FILES: {}, MAPPING: {}} and blobs.documents == set()
    assert await _settle(task, graph, kv, start=unsendable + 1) == 2


async def test_nothing_is_erased_while_node_cannot_say_what_a_message_carries() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1)
    graph.attachment(1)
    results = await _pass(_task(blobs, _Carried(down=True)), graph, kv, now=SETTLED + 24 * HOUR_MS)
    assert sum(r.failed for r in results) == 1 and graph.calls == [] and len(kv.values) == 1


async def test_a_failed_graph_read_erases_nothing_and_keeps_the_marker() -> None:
    """A read that failed is not a record that is gone: the stored file of a message that still carries it stays."""
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1)
    graph.attachment(1)
    graph.reads_fail = True
    carried = _Carried({"r1"})

    results = await _pass(_task(blobs, carried), graph, kv, now=SETTLED + 24 * HOUR_MS)

    assert sum(r.failed for r in results) == 1 and len(kv.values) == 1
    assert graph.calls == [] and blobs.documents == {"doc1", "v1"}
    assert "r1" in graph.nodes[RECORDS] and "v1" in graph.nodes[MAPPING]


async def test_a_record_of_another_org_or_source_under_a_marked_id_is_left() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await begin_upload(kv, "o1", [("r1", ""), ("r2", "")], SETTLED)
    graph.nodes[RECORDS]["r1"] = {"_key": "r1", "orgId": "o2", "connectorName": "ATTACHMENTS"}
    graph.nodes[RECORDS]["r2"] = {"_key": "r2", "orgId": "o1", "connectorName": "KB"}
    carried = _Carried()
    assert await _settle(_task(blobs, carried), graph, kv) == 2
    assert set(graph.nodes[RECORDS]) == {"r1", "r2"} and carried.asked == []


async def test_documents_another_record_reads_since_are_kept() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1)
    graph.nodes[RECORDS]["other"] = {"_key": "other", "orgId": "o1", "virtualRecordId": "v1"}
    await _settle(_task(blobs), graph, kv)
    assert blobs.documents == {"v1"} and "v1" in graph.nodes[MAPPING]
    assert "other" in graph.nodes[RECORDS]


async def test_dry_run_counts_and_erases_nothing() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    for n in range(PAGE + 3):
        await _upload(kv, graph, blobs, n)
    results = await _pass(_task(blobs), graph, kv, dry_run=True)
    assert len(kv.values) == PAGE + 3 and graph.calls == []
    assert sum(r.deleted for r in results) == PAGE + 3 and not results[-1].more


async def test_a_failed_erase_keeps_the_marker_for_a_later_pass() -> None:
    kv, graph = _Kv(), _Graph()
    failing = _Blobs(graph.calls, fail=True)
    await _upload(kv, graph, failing, 1)
    attempts = AttemptLedger(TaskState(), now_ms=NOW)
    results = await _pass(_task(failing), graph, kv, attempts=attempts)
    assert sum(r.failed for r in results) == 1 and len(kv.values) == 1
    assert "v1" in graph.nodes[MAPPING], "the graph goes last: a failed purge leaves the node a retry finds"

    healthy = _Blobs(graph.calls)
    healthy.documents = set(failing.documents)
    await _settle(_task(healthy), graph, kv)
    assert kv.values == {} and healthy.documents == set() and graph.nodes[MAPPING] == {}


async def test_one_batch_sweeps_at_most_a_page_and_goes_on_past_it_in_the_same_org() -> None:
    kv, graph = _Kv(), _Graph(orgs=("o1", "o2"))
    blobs = _Blobs(graph.calls)
    for n in range(PAGE + 2):
        await _upload(kv, graph, blobs, n)
    await _upload(kv, graph, blobs, 999, org="o2")

    task = _task(blobs)
    first = await task.run_batch(_ctx(graph, kv))
    assert first.more and first.cursor["index"] == 0 and isinstance(first.cursor["after"], str)
    assert len(blobs.documents) == 2 * 3

    second = await task.run_batch(_ctx(graph, kv, cursor=first.cursor))
    assert second.more and second.cursor == {"orgs": ["o1", "o2"], "index": 1}
    assert len(blobs.documents) == 2
    third = await task.run_batch(_ctx(graph, kv, cursor=second.cursor))
    assert not third.more and blobs.documents == set()
    assert await _settle(task, graph, kv, start=NOW + 1) == 2


async def test_a_marker_past_its_expiry_is_swept_once_more_then_dropped_and_logged_without_its_ids(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="app.services.chat_attachments.cancelled")
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1, at=NOW - MARKER_EXPIRY_MS)
    results = await _pass(_task(blobs), graph, kv)
    assert kv.values == {} and sum(r.deleted for r in results) == 1
    assert blobs.documents == set() and graph.nodes[MAPPING] == {}
    [line] = [r for r in caplog.records if "upload_marker_expired" in r.getMessage()]
    assert line.levelno == logging.WARNING
    assert "r1" not in line.getMessage() and "doc1" not in line.getMessage() and "v1" not in line.getMessage()


async def test_a_marker_past_its_expiry_keeps_a_record_a_client_may_still_send(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A tracked record is not one the abandoned-upload sweep discovers: dropped now, the marker strands it."""
    caplog.set_level(logging.WARNING, logger="app.services.chat_attachments.cancelled")
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    await _upload(kv, graph, blobs, 1, at=NOW - MARKER_EXPIRY_MS)
    graph.attachment(1)
    month = {"abandonedUploadHours": 30 * 24}

    for n in range(3):
        results = await _pass(_task(blobs), graph, kv, now=NOW + n * SETTLE_MS, retention=month)
        assert sum(r.deleted for r in results) == 0
    assert len(kv.values) == 1 and "r1" in graph.nodes[RECORDS] and blobs.documents == {"doc1", "v1"}
    assert not [r for r in caplog.records if "upload_marker_expired" in r.getMessage()]


async def test_a_kept_expired_marker_goes_once_its_record_can_no_longer_be_sent() -> None:
    kv, graph = _Kv(), _Graph()
    blobs = _Blobs(graph.calls)
    created = NOW - MARKER_EXPIRY_MS
    await _upload(kv, graph, blobs, 1, at=created)
    graph.attachment(1)
    month = {"abandonedUploadHours": 30 * 24}
    await _pass(_task(blobs), graph, kv, retention=month)
    assert len(kv.values) == 1

    results = await _pass(_task(blobs), graph, kv, now=created + 30 * 24 * HOUR_MS, retention=month)
    assert kv.values == {} and sum(r.deleted for r in results) == 1
    assert graph.nodes == {RECORDS: {}, FILES: {}, MAPPING: {}} and blobs.documents == set()


async def test_a_marker_past_its_expiry_whose_erase_fails_is_kept_for_a_later_pass() -> None:
    """Dropped unswept, the marker takes with it the only ids that name what is still stored."""
    kv, graph = _Kv(), _Graph()
    failing = _Blobs(graph.calls, fail=True)
    await _upload(kv, graph, failing, 1, at=NOW - MARKER_EXPIRY_MS)
    results = await _pass(_task(failing), graph, kv)
    assert sum(r.failed for r in results) == 1 and sum(r.deleted for r in results) == 0
    assert len(kv.values) == 1 and "v1" in graph.nodes[MAPPING]

    healthy = _Blobs(graph.calls)
    healthy.documents = set(failing.documents)
    await _pass(_task(healthy), graph, kv, now=NOW + SETTLE_MS)
    assert kv.values == {} and healthy.documents == set() and graph.nodes[MAPPING] == {}
