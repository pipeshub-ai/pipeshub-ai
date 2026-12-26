# ruff: noqa: ANN401
# Test doubles take and return whatever the code under test passes them.
# Test doubles take and return whatever the code under test passes them.

"""At unit level: a scan read through core equals the in-process read, and it uses today's cache keys.

The real ``VLMOCRStrategy`` runs on both sides. In-process it calls the model itself; remote it asks the endpoint, whose
reader is the same strategy code over the same model and cache. A replay of the remote run against the cache the
in-process run wrote is 100 % hits, and the final manifest the remote run closes lists exactly the keys that were stored.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.modules.parsers.pdf import vlm_ocr_strategy
from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy
from app.services.paid_cache import access as paid_cache_access
from app.services.paid_cache.cache import PaidResultCache
from app.services.paid_cache.run import clear_run
from app.services.paid_calls import vlm_page
from app.services.paid_calls.context import RemoteRecord
from app.services.paid_calls.interface import RunOutcome
from app.services.paid_calls.remote_vlm import remote_page_reader
from tests.support.paid_cache import CountingModel, MemoryResultStore, record_in_flight
from tests.unit.services.paid_calls.support import (
    Fabric,
    grant_context,
    make_world,
    remote_for,
)

PAGES = 8
ORG, REC, REV = "org-1", "rec-1", "rev-1"


def _render(numbers: list[int]) -> dict[int, str]:
    return {n: "data:image/png;base64," + base64.b64encode(f"render-of-page-{n}".encode()).decode() for n in numbers}


def _strategy(model: CountingModel, *, remote=None) -> VLMOCRStrategy:
    strategy = VLMOCRStrategy(logging.getLogger("test-vlm-remote"), MagicMock(), remote_pages=remote)
    strategy.PAGE_RENDER_BATCH_SIZE = 4
    strategy.CONCURRENCY_LIMIT = 3
    if remote is None:
        strategy.llm = model  # type: ignore[assignment]
    strategy.doc = MagicMock(pages=[MagicMock(width=10, height=20) for _ in range(PAGES)])
    strategy._pdf_path = "/unused.pdf"
    strategy._render_page_batch_to_base64 = _render  # type: ignore[method-assign]
    return strategy


@pytest.fixture
def memory(monkeypatch: pytest.MonkeyPatch) -> Any:
    store = MemoryResultStore()
    cache = PaidResultCache(store)
    monkeypatch.setattr(vlm_ocr_strategy, "paid_cache_for", lambda *_a, **_k: cache)
    monkeypatch.setattr(paid_cache_access, "paid_cache_for", lambda *_a, **_k: cache)
    yield store
    clear_run()


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The endpoint over fakeredis whose page reader is the real ``read_vlm_page`` on a counting model."""
    model = CountingModel("vlm")

    async def strategy_for(_config, _logger, _org) -> Any:
        return _strategy(model)

    monkeypatch.setattr(vlm_page, "_strategy", strategy_for)
    world = make_world(max_pages=PAGES)
    world.deps.page_reader = vlm_page.read_vlm_page
    return world, model


async def _remote_record(world, *, rec=REC, org=ORG) -> Any:
    paid = remote_for(Fabric({"core": world.app}))
    run = await paid.open_run(grant_context(org=org, rec=rec, rev=REV, jti="jti-eq"), orphan={})
    return paid, run


async def test_the_remote_read_equals_the_in_process_read_and_replays_its_cache(memory, core) -> None:
    world, model = core
    with record_in_flight(ORG, REC):
        local = await _strategy(model)._preprocess_document()
    paid_by_local = model.total
    keys_local = sorted(memory.results(ORG, REC))
    assert paid_by_local == PAGES == len(keys_local)

    paid, run = await _remote_record(world)
    remote = await _strategy(model, remote=remote_page_reader(RemoteRecord(paid, run)))._preprocess_document()
    await paid.close_run(run, RunOutcome.COMPLETED)

    assert remote["pages"] == local["pages"]
    assert remote["markdown"] == local["markdown"]
    assert model.total == paid_by_local                                    # a replay of the in-process cache: 100 % hits
    assert sorted(memory.results(ORG, REC)) == keys_local                  # the server computed today's keys
    manifest = json.loads(await memory.get(ORG, REC, f"manifests/{REV}/parse.json"))
    assert sorted(manifest["keys"]) == keys_local                         # the run's final manifest lists them all


async def test_a_remote_run_on_an_empty_cache_pays_once_per_page_and_stores_the_same_keys(memory, core) -> None:
    world, model = core
    paid, run = await _remote_record(world)
    result = await _strategy(model, remote=remote_page_reader(RemoteRecord(paid, run)))._preprocess_document()
    await paid.close_run(run, RunOutcome.COMPLETED)
    assert result["total_pages"] == PAGES and model.total == PAGES and model.duplicates == 0
    keys_remote = sorted(memory.results(ORG, REC))
    assert len(keys_remote) == PAGES
    # the same pages in-process, in a clean cache, store the same set of keys
    clean = MemoryResultStore()
    cache = PaidResultCache(clean)
    vlm_ocr_strategy.paid_cache_for = lambda *_a, **_k: cache  # restored by the fixture's monkeypatch
    with record_in_flight(ORG, REC):
        await _strategy(CountingModel("vlm"))._preprocess_document()
    assert sorted(clean.results(ORG, REC)) == keys_remote


async def test_a_foreign_record_never_reads_another_records_cached_page(memory, core) -> None:
    """The key's org and record come from the grant, so a second record pays for its own pages."""
    world, model = core
    paid, run = await _remote_record(world)
    await _strategy(model, remote=remote_page_reader(RemoteRecord(paid, run)))._preprocess_document()
    paid_before = model.total
    paid2, run2 = await _remote_record(world, rec="rec-2")
    await _strategy(model, remote=remote_page_reader(RemoteRecord(paid2, run2)))._preprocess_document()
    assert model.total == paid_before + PAGES
