"""Whoever is given access finds the item in search within seconds: the saved lists of the source are dropped after the commit.

The writer and the rules are the service's own; the store is stood in for.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.custom_source import people, rules, writer
from app.connectors.sources.custom_source.model import (
    AccessChange,
    Body,
    Change,
    Content,
    Facts,
    IngestContext,
    LedgerRow,
)
from tests.unit.connectors.sources.custom_source.memory_writer import access, user

if TYPE_CHECKING:
    from app.connectors.sources.custom_source.model import Grant

CONTEXT = IngestContext("o1", "s1", "u", "c", "r", frozenset())
ANN, BOB = user("ann@x.io"), user("bob@x.io")


class Source:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: dict[str, LedgerRow] = {}
        self.grants: dict[str, frozenset[Grant]] = defaultdict(frozenset)
        self.steps: list[str] = []
        self.at_once = AsyncMock()
        monkeypatch.setattr(writer, "ingest_rows_for", lambda _provider: MagicMock())
        monkeypatch.setattr(writer.people, "resolve", AsyncMock(return_value=defaultdict(people.Holder)))
        store = MagicMock(graph_provider=SimpleNamespace(is_write_conflict=lambda _e: False))
        self.writer = writer.Writer(SimpleNamespace(data_store_provider=store), MagicMock(), self.at_once, AsyncMock(),
                                    turns=writer.Turns(1))
        self.writer._processor_of = lambda _org: SimpleNamespace(_access_changed=self._access_changed)
        self.writer.send_unsent = self.writer._write_node = self.writer._stop_waiting = AsyncMock()
        self.writer._write_access = AsyncMock(return_value=())
        self.writer._facts = self._facts
        self.writer._transaction = self._transaction

    async def _access_changed(self, connector_ids: list[str]) -> None:
        assert connector_ids == ["s1"]
        self.steps.append("lists dropped")

    async def _facts(self, _state: object, _work: object, row: LedgerRow) -> Facts:
        return Facts(paused=False, removing_lists=0, has_children=False, has_items=False, below=0, parent_cycle=False, source_uses_all=False,
                     deleting_below=False, deleting_above=False, stored_grants=self.grants[row.external_id])

    async def _transaction(self, ctx: IngestContext, group: list, *_: object) -> tuple:
        ids = {w.external_id: rules.internal_id(ctx.org_id, ctx.connector_id, "item", w.external_id) for w in group}
        rows = {i: self.rows.get(i) or LedgerRow(ctx.org_id, ctx.connector_id, i, "item", name) for name, i in ids.items()}
        state = writer._Group(ctx, AsyncMock(), MagicMock(), rows, set(rows) - set(self.rows), defaultdict(people.Holder), {},
                              Counter(), writer._Tell())
        out = {w.index: await self.writer._entry(state, w, rows[ids[w.external_id]]) for w in group}
        self.rows |= state.rows
        self.steps.append("committed")
        return out, state.tell, state.narrowed

    async def push(self, version: int, *names: str, title: str = "t") -> None:
        changes = [Change("item", n, version=version, content=Content(title=title, body=Body("none")), access=access(1, "none", ANN)) for n in names]
        assert [o.error for o in await self.writer.apply(CONTEXT, changes)] == [None] * len(names)
        self.grants.update(dict.fromkeys(names, frozenset({ANN})))

    async def let_in(self, *names: str) -> None:
        changes = [AccessChange("item", n, version=2, base_version=1, add=(BOB,)) for n in names]
        outcomes = await self.writer.change_access(CONTEXT, changes)
        assert [(o.access, o.error) for o in outcomes] == [("applied", None)] * len(names)


@pytest.fixture
async def source(monkeypatch: pytest.MonkeyPatch) -> Source:
    made = Source(monkeypatch)
    await made.push(1, *(f"d{n}" for n in range(20)))
    assert made.steps == ["committed"], "nobody has a list that lacks a new item: it is told when it is indexed"
    made.steps.clear()
    return made


@pytest.mark.parametrize("count", [1, 20])
async def test_an_added_reader_drops_the_lists_once_after_the_commit(source: Source, count: int) -> None:
    await source.let_in(*(f"d{n}" for n in range(count)))
    assert source.steps == ["committed", "lists dropped"]
    source.at_once.assert_not_awaited()  # that is for access that is gone


@pytest.mark.parametrize("title", ["t", "renamed"], ids=["the same again", "another title"])
async def test_a_push_that_changes_no_access_drops_nothing(source: Source, title: str) -> None:
    await source.push(2, "d1", title=title)
    assert source.steps == ["committed"]
