"""The pace of kg.gone's sweep: after a connector is purged it runs every pass until it has seen every key once; otherwise a page that drops nothing waits IDLE_S."""
from __future__ import annotations

import contextlib

import pytest

from app.services.graph_db.postgres.kg import gone

ORG = "org-pace"


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> list:
    """The sweep's answers, in order: (keys dropped, page full)."""
    script: list = []

    async def sweep(_db, _org: str) -> tuple[int, bool]:
        return script.pop(0)

    monkeypatch.setattr(gone, "sweep", sweep)
    monkeypatch.setattr(gone, "_due", {})
    monkeypatch.setattr(gone, "_fast", set())
    monkeypatch.setattr(gone, "_cursor", {})
    monkeypatch.setattr(gone, "bind", lambda _ctx: contextlib.nullcontext())
    return script


def purged(monkeypatch: pytest.MonkeyPatch, n: int) -> None:
    async def purge_apps(_db, _org: str) -> int:
        return n
    monkeypatch.setattr(gone, "purge_apps", purge_apps)


async def test_after_a_purge_empty_full_pages_do_not_pause_the_sweep_until_it_ends(pages: list, monkeypatch: pytest.MonkeyPatch) -> None:
    purged(monkeypatch, 1)
    pages += [(0, True), (0, True), (3, True), (0, True)]
    assert await gone.run(None, ORG) == 4 and ORG in gone._fast and not pages        # 1 connector + 3 keys, all four pages taken
    purged(monkeypatch, 0)
    pages += [(0, True), (2, False)]
    assert await gone.run(None, ORG) == 2 and ORG not in gone._fast                  # the sweep ended: back to the idle pace
    assert await gone.run(None, ORG) == 0 and not pages                              # and nothing is due before IDLE_S


async def test_a_purge_starts_the_sweep_again_from_the_first_key(pages: list, monkeypatch: pytest.MonkeyPatch) -> None:
    gone._cursor[ORG] = 12345
    purged(monkeypatch, 1)
    pages += [(0, False)]
    await gone.run(None, ORG)
    assert ORG not in gone._cursor and not pages


async def test_without_a_purge_a_page_that_drops_nothing_waits(pages: list, monkeypatch: pytest.MonkeyPatch) -> None:
    purged(monkeypatch, 0)
    pages += [(5, True), (0, True), (9, True)]
    assert await gone.run(None, ORG) == 5 and pages == [(9, True)]
    assert await gone.run(None, ORG) == 0 and pages == [(9, True)]
