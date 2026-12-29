"""An edition may show a record's state from more than its own row: ``/status`` and ``/problems`` both use it."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from fastapi import HTTPException

from app import edition_services
from app.connectors.sources.custom_source import admin_router, problems, router
from tests.unit.connectors.sources.custom_source.test_problems import (
    ORG,
    SOURCE,
    Stores,
    row,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.asyncio

CTX = SimpleNamespace(org_id=ORG, connector_id=SOURCE)


class Graph:
    async def get_nodes_by_field_in(self, _collection: str, _field: str, ids: list[str], _fields: list[str], **_: object) -> list:
        stored = {"a": (ORG, SOURCE), "b": (ORG, SOURCE), "theirs": ("org-2", SOURCE), "other": (ORG, "src-2")}
        return [{"id": i, "orgId": stored[i][0], "connectorId": stored[i][1], "indexingStatus": "COMPLETED", "reason": None}
                for i in ids if i in stored]


@pytest.fixture(autouse=True)
def nothing_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ready(*_: object) -> list:
        return []

    monkeypatch.setattr(problems, "_ready", ready)


class Hooks:
    """``failed`` are the records an edition shows as failed; ``asked`` what the hook was given."""

    def __init__(self, *failed: str) -> None:
        self.failed, self.asked, self.broken = set(failed), [], False

    async def shown(self, rows: list, _graph: object) -> None:
        if self.broken:
            raise ConnectionError("down")
        self.asked += [r["id"] for r in rows]
        for r in rows:
            if r["id"] in self.failed:
                r.update(indexingStatus="FAILED", reason="shown reason", id="theirs", orgId="org-2")
        rows.append({"id": "theirs", "indexingStatus": "FAILED"})

    async def more(self, _graph: object, org_id: str, connector_id: str, after: str, limit: int) -> dict:
        assert (org_id, connector_id) == (ORG, SOURCE)
        if self.broken:
            raise ConnectionError("down")
        return {i: {"indexingStatus": "FAILED", "reason": "shown reason"} for i in sorted(self.failed) if i > after} \
            if limit else {}


def use(monkeypatch: pytest.MonkeyPatch, hooks: Hooks) -> None:
    edition = replace(edition_services.custom_source_edition(), shown_records=hooks.shown, more_unsearchable=hooks.more)
    monkeypatch.setattr(edition_services, "custom_source_edition", lambda: edition)


def without(monkeypatch: pytest.MonkeyPatch) -> None:
    edition = replace(edition_services.custom_source_edition(), shown_records=None, more_unsearchable=None)
    monkeypatch.setattr(edition_services, "custom_source_edition", lambda: edition)


async def walk(stores: Stores, limit: int, between: object = None) -> list:
    found, cursor = [], None
    while True:
        answer = await problems.page(stores, stores, ORG, SOURCE, cursor, str(limit))
        found += [(p["id"], p["code"], p["message"]) for p in answer["problems"]]
        cursor = answer["nextCursor"]
        if cursor is None:
            return found
        if between is not None:
            between()


async def test_without_a_hook_a_record_is_shown_as_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    without(monkeypatch)
    records = await router._records(Graph(), CTX, ["a", "theirs", "other"])
    assert records == {"a": {"id": "a", "orgId": ORG, "connectorId": SOURCE, "indexingStatus": "COMPLETED", "reason": None}}
    stores = Stores(row("a"), row("b"), failed=("b",))
    assert await walk(stores, 10) == [("x-b", "indexing_failed", "no text in the file")]


async def test_the_shown_state_is_used_in_both_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    hooks = Hooks("a")
    use(monkeypatch, hooks)
    records = await router._records(Graph(), CTX, ["a", "b", "theirs", "other"])
    # only the caller's records are given to the hook, and it changes their state and reason and nothing else
    assert sorted(hooks.asked) == ["a", "b"]
    assert sorted(records) == ["a", "b"]
    assert records["a"] == {"id": "a", "orgId": ORG, "connectorId": SOURCE, "indexingStatus": "FAILED", "reason": "shown reason"}
    assert records["b"]["indexingStatus"] == "COMPLETED"
    # an id the hook names without a row of this source is not listed
    hooks.failed.add("nobody")
    assert await walk(Stores(row("a"), row("b")), 10) == [("x-a", "indexing_failed", "shown reason")]


async def test_a_stored_failure_that_is_shown_as_waiting_is_not_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def shown(rows: list, _graph: object) -> None:
        for r in rows:
            r["indexingStatus"] = "QUEUED"

    edition = replace(edition_services.custom_source_edition(), shown_records=shown)
    monkeypatch.setattr(edition_services, "custom_source_edition", lambda: edition)
    assert await walk(Stores(row("a"), failed=("a",)), 10) == []


@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_pages_are_complete_and_without_repeats_while_records_change(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    hooks = Hooks("b", "d", "e")
    use(monkeypatch, hooks)
    stores = Stores(*[row(i) for i in "abcdefg"], failed=("a", "f"))

    def change() -> None:  # one already listed goes on to another way of failing; one still ahead starts to fail
        hooks.failed.discard("b")
        stores.failed.add("b")
        hooks.failed.add("g")

    listed = [entry[0] for entry in await walk(stores, limit, change)]
    assert listed == ["x-a", "x-b", "x-d", "x-e", "x-f", "x-g"]


async def test_a_state_that_cannot_be_read_is_refused_as_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    hooks = Hooks()
    hooks.broken = True
    use(monkeypatch, hooks)
    with pytest.raises(HTTPException) as refused:
        await router._records(Graph(), CTX, ["a"])
    assert (refused.value.status_code, "Retry-After" in refused.value.headers) == (503, True)
    with pytest.raises(problems.ShownUnreadable):
        await walk(Stores(row("a")), 10)


@pytest.mark.parametrize("route", ["public", "admin"])
async def test_get_problems_is_refused_as_retryable(monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    hooks = Hooks()
    hooks.broken = True
    use(monkeypatch, hooks)
    stores = Stores(row("a"))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(graph_provider=stores)), query_params={})

    async def bound(*_: object) -> object:
        return CTX

    async def source(*_: object) -> tuple:
        return ORG, {}

    @asynccontextmanager
    async def place(*_: object) -> AsyncIterator[None]:
        yield

    for module in (router, admin_router):
        monkeypatch.setattr(module, "ingest_rows_for", lambda _graph: stores)
    monkeypatch.setattr(router, "_bind", bound)
    monkeypatch.setattr(router, "_source_doc", source)
    monkeypatch.setattr(router, "_process", lambda _request: SimpleNamespace(reading=None))
    monkeypatch.setattr(router, "_place", place)
    monkeypatch.setattr(admin_router, "_source", source)
    with pytest.raises(HTTPException) as refused:
        await (router.read_problems(request) if route == "public" else admin_router.list_problems(SOURCE, request))
    assert (refused.value.status_code, "Retry-After" in refused.value.headers) == (503, True)
