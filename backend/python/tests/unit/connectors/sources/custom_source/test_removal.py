"""Where the removal of a custom source is wired in, and its call to the Node backend. What it does to the stores is
in ``tests/integration/graph_db/source_removal_cases.py``."""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.config.constants.service import TokenScopes, config_node_constants
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    RestoreRefused,
)
from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.connectors.sources.custom_source import removal
from app.connectors.sources.custom_source.upload_storage import StorageElsewhere
from app.services.graph_db.ingest_rows import UploadRow
from app.services.janitor.registry import default_tasks
from app.services.principal_lifecycle import org_purge
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import Callable

async def _call_node(monkeypatch: pytest.MonkeyPatch, answer: Callable[[httpx.Request], httpx.Response]) -> None:
    config = InMemoryConfigService()
    config.values[config_node_constants.SECRET_KEYS.value] = {"scopedJwtSecret": "s" * 32}
    monkeypatch.setattr(removal, "ingest_rows_for", lambda _provider: MagicMock())
    monkeypatch.setattr(removal, "nodejs_endpoint", AsyncMock(return_value="http://node"))
    client = httpx.AsyncClient
    monkeypatch.setattr(
        removal.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(answer), **kw))
    monkeypatch.setattr(removal, "mint_service_token", lambda _secret, claims: f"{claims['orgId']} {claims['scopes']}")
    await removal.source_removal(MagicMock(), config).remove_access("org-1", "source-1")


async def test_the_node_backend_is_asked_with_a_token_of_the_org_and_that_scope_only(monkeypatch) -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    await _call_node(monkeypatch, answer)

    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == "http://node/api/v1/connectors/internal/custom-sources/source-1/remove-access"
    assert request.headers["authorization"] == f"Bearer org-1 ['{TokenScopes.CUSTOM_SOURCE_REMOVE.value}']"


@pytest.mark.parametrize("status", [200, 401, 404, 500])
async def test_any_other_answer_is_not_a_removal(monkeypatch, status: int) -> None:
    with pytest.raises(removal.SourceRemovalError):
        await _call_node(monkeypatch, lambda _r: httpx.Response(status))


async def test_the_trash_gives_nothing_of_a_custom_source_back() -> None:
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={"type": "Custom Source", "orgId": "org-1"})
    graph.restore_records = AsyncMock()
    store = GraphTransactionStore(graph, "tx")

    with pytest.raises(RestoreRefused) as refused:
        await store.restore_records([{"id": "r1", "set": {}}], "batch", connector_id="source-1")

    assert refused.value.code == 403
    graph.restore_records.assert_not_awaited()


def test_the_janitor_runs_the_removal() -> None:
    assert "customSourceRemoval" in [t.name for t in default_tasks(MagicMock(), None)]


def test_the_org_erase_keeps_the_intents_in_its_list() -> None:
    assert removal.PENDING_DIRECTORY in org_purge._INTENT_DIRECTORIES


def _leaving(error: Exception) -> tuple[removal.SourceRemoval, MagicMock]:
    """A removal of a source with one file, whose delete ends in ``error``."""
    @asynccontextmanager
    async def transaction(*, explicit: bool | None = None):  # noqa: ANN202
        yield MagicMock()

    row = UploadRow("org-1", "source-1", "up_1", "owner", "kept", 1, 1, document_id="d1")
    rows = MagicMock(
        source_uploads=AsyncMock(side_effect=[[row], []]), move_upload=AsyncMock(), delete_uploads=AsyncMock(),
        delete_source_page=AsyncMock(return_value=0),
    )
    made = removal.SourceRemoval(
        MagicMock(), AsyncMock(side_effect=error), AsyncMock(), AsyncMock(), rows=rows, now_ms=lambda: 10**13)
    made._store = MagicMock(transaction=transaction)
    return made, rows


@pytest.mark.parametrize("error", [StorageElsewhere(), RuntimeError("down")], ids=["elsewhere", "failed"])
async def test_a_file_that_was_not_deleted_keeps_the_removal_open(error: Exception) -> None:
    made, rows = _leaving(error)

    with pytest.raises(removal.SourceRemovalError):
        await made.remove_data("org-1", "source-1", float("inf"))

    rows.delete_uploads.assert_not_awaited()


async def test_the_last_try_leaves_a_file_on_a_storage_no_longer_in_use_and_says_so(caplog) -> None:
    made, rows = _leaving(StorageElsewhere())

    assert await made.remove_data("org-1", "source-1", float("inf"), last_try=True) is None

    rows.delete_uploads.assert_awaited_once()
    assert "custom_source.files_left source=source-1 count=1 reason=storage_changed uploads=up_1" in caplog.text


async def test_the_last_try_gives_up_no_file_whose_delete_failed() -> None:
    made, rows = _leaving(RuntimeError("down"))

    with pytest.raises(removal.SourceRemovalError):
        await made.remove_data("org-1", "source-1", float("inf"), last_try=True)

    rows.delete_uploads.assert_not_awaited()


@pytest.mark.parametrize(("tries", "last"), [(0, False), (removal.ELSEWHERE_TRIES - 2, False), (removal.ELSEWHERE_TRIES - 1, True)])
async def test_the_janitor_says_which_try_is_the_last(monkeypatch, tries: int, last: bool) -> None:
    intent = {"orgId": "org-1", "connectorId": "source-1", "attempts": tries}
    monkeypatch.setattr(removal, "_INTENTS", MagicMock(list=AsyncMock(return_value=[intent]), clear=AsyncMock(return_value=True)))
    monkeypatch.setattr(removal, "owner_of", lambda i: i["orgId"])
    source = MagicMock(settle=AsyncMock(return_value="done"))

    await removal.SourceRemovalTask(source).run_batch(MagicMock(now_ms=1, dry_run=False, raw_config_service=InMemoryConfigService()))

    assert source.settle.await_args.kwargs == {"last_try": last}


@pytest.mark.parametrize(("app", "answer"), [
    ({"orgId": "org-1"}, "kept"),
    ({"orgId": "org-1", "status": "DELETING"}, "deleting"),
    ({}, "kept"),       # it names no org: that is no proof that it is gone
    ({"orgId": "org-2"}, "done"),
    (None, "done"),
], ids=["living", "being-deleted", "names-no-org", "another-org", "gone"])
async def test_only_a_source_the_org_no_longer_has_is_removed(app: dict | None, answer: str) -> None:
    made, _ = _leaving(RuntimeError("not asked"))
    made.graph.get_document = AsyncMock(return_value=app)
    made.remove_data, made.remove_access = AsyncMock(return_value=None), AsyncMock()

    assert await made.settle("org-1", "source-1", float("inf")) == answer

    assert made.remove_data.await_count == made.remove_access.await_count == (answer == "done")
