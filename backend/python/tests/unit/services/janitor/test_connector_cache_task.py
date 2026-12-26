"""``connectorCacheOrphans``: every host removes the git cache of connectors the graph no longer has (what may go is tested in
``tests/unit/connectors/core/content_cache/test_sweeper.py``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.tombstone import CACHE_DIR_ENV, SCRATCH_ENV
from app.services.janitor.connector_cache import ConnectorCacheOrphansTask
from tests.unit.services.janitor.support import FakeGraph, make_ctx

if TYPE_CHECKING:
    from pathlib import Path

APPS = CollectionNames.APPS.value


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(CACHE_DIR_ENV, str(tmp_path / "cache"))
    monkeypatch.setenv(SCRATCH_ENV, str(tmp_path / "scratch"))
    for connector in ("deleted", "off"):
        (layout.connector_dir(tmp_path / "cache", "org-a", connector) / "r1" / "content.git").mkdir(parents=True)
    return tmp_path / "cache" / "org-a"


async def test_the_source_code_of_a_deleted_connector_goes_without_any_sync(cache: Path) -> None:
    graph = FakeGraph()
    graph.put(APPS, "off", orgId="org-a", isActive=False)  # turned off, not deleted: no status

    result = await ConnectorCacheOrphansTask().run_batch(make_ctx(graph))

    assert [d.name for d in cache.iterdir()] == ["off"] and (result.deleted, result.more) == (1, False)


async def test_a_graph_that_cannot_be_read_and_a_dry_run_remove_nothing(cache: Path) -> None:
    graph = FakeGraph()
    graph.fail_on = {"get_document"}
    assert (await ConnectorCacheOrphansTask().run_batch(make_ctx(graph))).skipped == 2
    graph.fail_on = set()
    assert (await ConnectorCacheOrphansTask().run_batch(make_ctx(graph, dry_run=True))).deleted == 2
    assert {d.name for d in cache.iterdir()} == {"deleted", "off"}


def test_every_host_runs_it_live() -> None:
    task = ConnectorCacheOrphansTask()
    assert (task.leased, task.default_enabled, task.default_dry_run) == (False, True, False)
