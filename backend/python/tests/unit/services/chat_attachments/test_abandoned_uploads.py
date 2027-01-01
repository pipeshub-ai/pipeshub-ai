"""The abandoned chat upload sweep: untracked uploads no message carries, past the window, are erased."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from app.services.chat_attachments import abandoned
from app.services.chat_attachments.abandoned import (
    PAGE,
    CarriedLookupError,
    ChatAbandonedUploadsTask,
    NodeCarriedLookup,
    UploadUse,
)
from app.services.janitor.settings import HOUR_MS, RetentionSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import BatchResult, JanitorContext, JanitorTask

NOW = 1_800_000_000_000
OLD = NOW - 48 * HOUR_MS
RECENT = NOW - HOUR_MS


def _record(key: str, org: str = "o1", created: int = OLD, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "_key": key, "orgId": org, "connectorName": "ATTACHMENTS", "connectorId": f"attachments_{org}", "recordType": "FILE",
        "createdAtTimestamp": created, **extra,
    }


class _Graph:
    def __init__(self, records: list[dict[str, Any]], orgs: tuple[str, ...] = ("o1",)) -> None:
        self.records = records
        self.orgs = orgs
        self.filters: list[dict[str, Any]] = []

    async def get_all_orgs(self, *, active: bool = True, is_external: bool = False, raise_on_error: bool = False) -> list[dict[str, Any]]:
        return [] if is_external else [{"_key": o} for o in self.orgs]

    async def get_documents_paginated(self, collection, *, skip, limit, filters, sort_field, raise_on_error, after_key) -> list[dict[str, Any]]:
        self.filters.append(filters)
        rows = sorted(
            (r for r in self.records if all(r.get(k) == v for k, v in filters.items())), key=lambda r: r["_key"],
        )
        return [r for r in rows if after_key is None or r["_key"] > after_key][:limit]


def _ctx(
    graph: _Graph | None, *, dry_run: bool = False, stored: dict | None = None, env: dict[str, str] | None = None,
    cursor: dict | None = None, attempts: AttemptLedger | None = None,
) -> JanitorContext:
    return JanitorContext(
        app_container=None, graph_provider=graph, config_service=MagicMock(), raw_config_service=MagicMock(),
        settings=RetentionSettings.from_config({"tasks": {"chatAbandonedUploads": stored}} if stored else {}, env=env or {}), task=MagicMock(dry_run=dry_run), cursor=cursor or {},
        attempts=attempts if attempts is not None else AttemptLedger(TaskState(), now_ms=NOW), now_ms=NOW, logger=MagicMock(),
    )


def _task(
    carried: set[str] | Exception, erased: list[str], fail: set[str] = frozenset(), told: dict[str, str] | None = None,
    gone: set[str] = frozenset(),
) -> ChatAbandonedUploadsTask:
    async def lookup(org_id: str, ids: list[str], uploaders: dict[str, str] | None = None) -> UploadUse:
        if told is not None:
            told.update(uploaders or {})
        if isinstance(carried, Exception):
            raise carried
        return UploadUse(frozenset((carried | gone) & set(ids)), frozenset(gone & set(ids)))

    async def erase(org_id: str, record_id: str, record: dict[str, Any]) -> int:
        if record_id in fail:
            raise RuntimeError("storage down")
        erased.append(record_id)
        return 1

    return ChatAbandonedUploadsTask(uses=lookup, erase=erase)


async def _run_all(task: ChatAbandonedUploadsTask, graph: _Graph, **kw: Any) -> list[BatchResult]:  # noqa: ANN401
    results, cursor = [], {}
    for _ in range(20):
        result = await task.run_batch(_ctx(graph, cursor=cursor, **kw))
        results.append(result)
        cursor = result.cursor or {}
        if not result.more:
            break
    return results


def test_is_a_dry_run_janitor_task_on_the_upload_window() -> None:
    task = ChatAbandonedUploadsTask()
    assert isinstance(task, JanitorTask)
    assert task.name == "chatAbandonedUploads" and task.default_dry_run is True and task.leased
    assert task.setting_keys == ("abandonedUploadHours",)


async def test_erases_only_old_untracked_uploads_no_message_carries() -> None:
    graph = _Graph([
        _record("a"),                               # abandoned
        _record("b"),                               # carried by a message
        _record("c", created=RECENT),               # inside the window
        _record("d", awaitingSend=True),            # the unsent collector's
        _record("e", awaitingSend=False),           # tracked and sent
        _record("f", recordType="ARTIFACT"),        # an artifact filed under the attachments connector
        _record("g", connectorName="KB"),
        _record("h", org="o2"),                     # another org's: its own walk
    ], orgs=("o1",))
    erased: list[str] = []
    results = await _run_all(_task({"b"}, erased), graph)
    assert erased == ["a"]
    assert sum(r.deleted for r in results) == 1
    # the connector id is what an index holds: by its name alone each page passes the org's records
    assert graph.filters[0] == {"orgId": "o1", "connectorId": "attachments_o1", "connectorName": "ATTACHMENTS", "recordType": "FILE"}
    assert results[-1].cursor == {} and not results[-1].more


async def test_asks_with_the_uploader_each_record_names() -> None:
    told: dict[str, str] = {}
    graph = _Graph([_record("a", uploaderUserId="user-a"), _record("b")])
    await _run_all(_task({"a", "b"}, [], told=told), graph)
    assert told == {"a": "user-a"}


async def test_dry_run_counts_and_erases_nothing() -> None:
    graph = _Graph([_record("a"), _record("b")])
    erased: list[str] = []
    results = await _run_all(_task(set(), erased), graph, dry_run=True)
    assert erased == []
    assert sum(r.deleted for r in results) == 2


async def test_a_deleted_chats_files_go_tracked_or_not_and_without_waiting_for_the_dry_run() -> None:
    graph = _Graph([
        _record("a"),                               # abandoned: the dry run keeps it
        _record("b"),                               # a live chat's
        _record("c"),                               # a deleted chat's
        _record("d", awaitingSend=False),           # the same, tracked
        _record("e", created=RECENT),               # the same, inside the window
    ])
    erased: list[str] = []
    results = await _run_all(_task({"b"}, erased, gone={"c", "d", "e"}), graph, dry_run=True)
    assert erased == ["c", "d"]
    assert sum(r.deleted for r in results) == 1     # what the dry run would take
    erased.clear()
    results = await _run_all(_task({"b"}, erased, gone={"c", "d", "e"}), graph)
    assert erased == ["a", "c", "d"]
    assert sum(r.deleted for r in results) == 3


@pytest.mark.parametrize(
    "asked", [{"stored": {"dryRun": True}}, {"env": {"JANITOR_CHAT_ABANDONED_UPLOADS_DRY_RUN": "true"}}], ids=["stored", "env"],
)
async def test_a_dry_run_that_is_asked_for_keeps_a_deleted_chats_files(asked: dict[str, Any]) -> None:
    erased: list[str] = []
    results = await _run_all(_task(set(), erased, gone={"c"}), _Graph([_record("c")]), dry_run=True, **asked)
    assert erased == []
    assert sum(r.deleted for r in results) == 1


async def test_node_failure_erases_nothing_and_keeps_the_cursor() -> None:
    graph = _Graph([_record("a")])
    erased: list[str] = []
    result = await _task(CarriedLookupError("status 503"), erased).run_batch(_ctx(graph))
    assert erased == []
    assert result.failed == 1 and result.deleted == 0 and not result.more
    assert result.cursor == {"orgs": ["o1"], "index": 0, "after": None}


async def test_walks_every_org_and_pages_by_key() -> None:
    records = [_record(f"k{i:04d}") for i in range(PAGE + 3)] + [_record("z", org="o2")]
    graph = _Graph(records, orgs=("o1", "o2"))
    erased: list[str] = []
    results = await _run_all(_task(set(), erased), graph)
    assert len(erased) == PAGE + 4
    assert [r.more for r in results] == [True, True, False]
    assert results[0].cursor == {"orgs": ["o1", "o2"], "index": 0, "after": f"k{PAGE - 1:04d}"}


async def test_a_failing_upload_is_retried_then_skipped() -> None:
    graph = _Graph([_record("a"), _record("b")])
    erased: list[str] = []
    ledger = AttemptLedger(TaskState(), now_ms=NOW, max_attempts=1)
    first = await _task(set(), erased, fail={"a"}).run_batch(_ctx(graph, attempts=ledger))
    assert first.failed == 1 and erased == ["b"]
    second = await _task(set(), erased, fail={"a"}).run_batch(_ctx(graph, attempts=ledger))
    assert second.skipped == 1 and second.failed == 0


async def test_no_graph_or_no_org_does_nothing() -> None:
    erased: list[str] = []
    assert (await _task(set(), erased).run_batch(_ctx(None))).processed == 0
    assert (await _task(set(), erased).run_batch(_ctx(_Graph([], orgs=())))).cursor == {}


class _Config:
    def __init__(self, secret: str | None = "s3cret") -> None:
        self.secret = secret

    async def get_config(self, key: str, default: object = None, use_cache: bool = False) -> object:
        if "secret" in key.lower():
            return {"scopedJwtSecret": self.secret} if self.secret else {}
        return {"nodejs": {"endpoint": "http://node:3000/"}}


async def test_node_lookup_asks_with_the_scoped_token(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = request.content
        return httpx.Response(200, json={"carried": ["r1"]})

    real = httpx.AsyncClient
    monkeypatch.setattr(abandoned.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    minted: list[dict] = []
    monkeypatch.setattr(abandoned, "mint_service_token", lambda secret, claims: minted.append(claims) or "tok")
    assert await NodeCarriedLookup(_Config())("o1", ["r1", "r2"]) == {"r1"}
    assert json.loads(seen["body"]) == {"recordIds": ["r1", "r2"]}
    assert await NodeCarriedLookup(_Config())("o1", ["r1", "r2"], {"r1": "user-a"}) == {"r1"}
    assert json.loads(seen["body"]) == {"recordIds": ["r1", "r2"], "uploaders": {"r1": "user-a"}}
    assert seen["url"] == "http://node:3000/api/v1/conversations/internal/attachments/carried"
    assert seen["auth"] == "Bearer tok"
    assert minted == [{"orgId": "o1", "scopes": ["conversation:attachment-refs"]}] * 2


@pytest.mark.parametrize(
    ("answer", "gone"), [({"deletedOnly": ["r2"]}, {"r2"}), ({}, set())], ids=["told", "a Node of the release before"],
)
async def test_node_lookup_reads_what_only_deleted_chats_carry(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], gone: set[str],
) -> None:
    real = httpx.AsyncClient
    body = {"carried": ["r1", "r2"], **answer}
    monkeypatch.setattr(
        abandoned.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)), **kw),
    )
    use = await NodeCarriedLookup(_Config()).uses("o1", ["r1", "r2"], {})
    assert use == UploadUse(frozenset({"r1", "r2"}), frozenset(gone))


@pytest.mark.parametrize("status", [401, 500])
async def test_node_lookup_raises_on_a_refusal(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    real = httpx.AsyncClient
    monkeypatch.setattr(
        abandoned.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(status, json={})), **kw),
    )
    with pytest.raises(CarriedLookupError):
        await NodeCarriedLookup(_Config())("o1", ["r1"])


async def test_node_lookup_raises_without_the_secret() -> None:
    with pytest.raises(CarriedLookupError):
        await NodeCarriedLookup(_Config(secret=None))("o1", ["r1"])


# A 200 that says nothing readable is no answer: the delete route answers 503 (try again), not a bare 500, and the
# janitor keeps its page for a later pass.
@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (b"<html>a proxy's page</html>", "text/html"),
        (b'["r1"]', "application/json"),
        (b'{"carried": "r1"}', "application/json"),
        (b'{"carried": ["r1"], "deletedOnly": "r1"}', "application/json"),
    ],
    ids=["not-json", "not-an-object", "carried-not-a-list", "deleted-only-not-a-list"],
)
async def test_node_lookup_raises_on_an_unreadable_answer(
    monkeypatch: pytest.MonkeyPatch, body: bytes, content_type: str,
) -> None:
    real = httpx.AsyncClient
    monkeypatch.setattr(
        abandoned.httpx, "AsyncClient",
        lambda **kw: real(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, content=body, headers={"content-type": content_type}),
            ),
            **kw,
        ),
    )
    with pytest.raises(CarriedLookupError):
        await NodeCarriedLookup(_Config())("o1", ["r1"])
