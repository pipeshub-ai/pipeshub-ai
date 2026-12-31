"""One real push, one refused, one retried and one cleaned upload: each is counted and logged, and no line or label holds
an address, a name, an item id or a key."""

from __future__ import annotations

import contextlib
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.custom_source import watch, writer
from app.connectors.sources.custom_source.model import Outcome, Problem
from tests.support.log_capture import assert_not_logged
from tests.unit.connectors.sources.custom_source.test_cleanup import sweep
from tests.unit.connectors.sources.custom_source.test_content import checked
from tests.unit.connectors.sources.custom_source.test_router import (
    NOTE,
    SOURCE,
    World,
    Writer,
    token,
    world,
)
from tests.unit.connectors.sources.custom_source.upload_fakes import DAY, MINUTE
from tests.unit.connectors.sources.custom_source.upload_fakes import World as Uploads

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

__all__ = ["world"]  # the fixture

SECRETS = ("dana@acme.com", "Quarterly plan of Dana", "note-secret-77", token())
ITEM = {**NOTE, "id": SECRETS[2], "title": SECRETS[1],
        "access": {**NOTE["access"], "grants": [{"type": "user", "email": SECRETS[0]}]}}


@pytest.fixture
def lines(caplog: pytest.LogCaptureFixture) -> Iterator[Callable[[], list[str]]]:
    watch.reset()
    caplog.set_level(logging.INFO, logger=watch.logger.name)

    def written() -> list[str]:
        records = [r for r in caplog.records if r.name == watch.logger.name]
        assert_not_logged(records, *SECRETS)  # fields and tracebacks too, not only the message
        return [r.getMessage() for r in records]

    yield written
    watch.reset()


def total(name: str, *labels: str) -> float:
    return next((value for at, value in watch.metrics_snapshot().get(name, []) if at == list(labels)), 0.0)


def nothing_personal(written: list[str]) -> None:
    labels = [v for rows in watch.metrics_snapshot().values() for at, _ in rows for v in at]
    for text in (*written, *labels):
        assert not [s for s in SECRETS if s in text], text


async def test_a_push_is_counted_and_logged(world: World, lines) -> None:
    answer = await world.post("/items", {"items": [ITEM]})

    assert answer.status_code == 200 and answer.json()["failed"] == 0, answer.text
    assert total(watch.REQUESTS, "items") == 1 and total(watch.REQUEST_SECONDS, "items") > 0
    assert total(watch.PLACE_WAIT_SECONDS, "items") >= 0
    [line] = lines()
    assert line.startswith(f"custom_source.write source={SOURCE} cred=ingest-client route=items items=1 refused=0 ")
    nothing_personal(lines())


async def test_a_refusal_is_counted_and_an_entry_s_is_logged(world: World, lines) -> None:
    answer = await world.post("/items", {"items": [{"id": SECRETS[2], "title": SECRETS[1]}]})

    assert answer.json()["failed"] == 1, answer.text
    code = answer.json()["results"][0]["error"]["code"]
    assert total(watch.REFUSALS, code) == 1
    assert f"refused=1 codes={code}:1" in lines()[0]
    world.graph.apps[0]["isActive"] = False

    async def paused(method: str, changes: list) -> list:
        return [Outcome(0, c.entity, c.external_id, error=Problem("source_paused")) for c in changes]

    world.writer.answer = paused
    assert (await world.post("/items", {"items": [ITEM]})).status_code == 200
    assert total(watch.REFUSALS, "source_paused") == 1 and total(watch.REQUESTS, "items") == 2
    nothing_personal(lines())


async def test_a_write_tried_again_is_counted_and_its_push_logged(world: World, lines, monkeypatch) -> None:
    class Conflict(Exception):
        pass

    real = writer.Writer.__new__(writer.Writer)     # its retry and commit steps, over a transaction that loses once
    real._store = real._ask = real._open_people = None
    real._turns, real._retry_seconds = writer.Turns(2), 30
    real._provider = SimpleNamespace(is_write_conflict=lambda e: isinstance(e, Conflict),
                                     is_transient_error=lambda e, explicit: False)

    @contextlib.asynccontextmanager
    async def dropping(_ctx: object) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace()

    real.dropping_access, real._tell = dropping, AsyncMock()
    real._transaction = AsyncMock(side_effect=[Conflict(), ({0: None}, None, False)])
    monkeypatch.setattr(writer.people, "resolve", AsyncMock(return_value={}))

    async def answer(method, changes) -> list:
        work = SimpleNamespace(removal=True, grants=list, entry=None, index=0, request=writer._Request())
        await real._write(world.context, [work], None, deadline=None, background=False)
        return [Writer.applied(method, change) for change in changes]

    world.writer.answer = answer
    pushed = await world.post("/items", {"items": [ITEM]})

    assert pushed.json()["failed"] == 0, pushed.text
    assert total(watch.RETRIES) == 1 and total(watch.COMMITS) == 2 and total(watch.COMMIT_SECONDS) >= 0
    assert "items=1 refused=0" in lines()[0]
    nothing_personal(lines())


async def test_a_cleaned_upload_is_counted_and_logged(lines) -> None:
    uploads = Uploads()
    await checked(uploads)
    uploads.now += DAY + MINUTE

    await sweep(uploads)

    assert uploads.states() == [] and total(watch.REMOVED["uploads"]) == 1
    [line] = [x for x in lines() if x.startswith("custom_source.sweep ")]
    assert "kind=uploads deleted=1 failed=0" in line and "source=invalid" not in line
    nothing_personal(lines())
