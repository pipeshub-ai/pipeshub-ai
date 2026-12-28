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
DELETED, OFF = "0b7f3c52-6a1d-4c1e-9f55-1f0d6a3f7e01", "0b7f3c52-6a1d-4c1e-9f55-1f0d6a3f7e02"


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(CACHE_DIR_ENV, str(tmp_path / "cache"))
    monkeypatch.setenv(SCRATCH_ENV, str(tmp_path / "scratch"))
    for connector in (DELETED, OFF):
        (layout.connector_dir(tmp_path / "cache", "org-a", connector) / "r1" / "content.git").mkdir(parents=True)
    return tmp_path / "cache" / "org-a"


async def test_the_source_code_of_a_deleted_connector_goes_without_any_sync(cache: Path) -> None:
    graph = FakeGraph()
    graph.put(APPS, OFF, orgId="org-a", isActive=False)  # turned off, not deleted: no status

    result = await ConnectorCacheOrphansTask().run_batch(make_ctx(graph))

    assert [d.name for d in cache.iterdir()] == [OFF] and (result.deleted, result.more) == (1, False)


async def test_a_folder_that_is_not_named_like_a_connector_is_never_removed(cache: Path) -> None:
    """The cache root is a setting. ``staging`` is a name our cache uses, and one that other people use too."""
    project = cache.parent / "uploads" / "2026" / "project"
    (project / "staging").mkdir(parents=True)
    (project / "important.pdf").write_text("pdf")

    result = await ConnectorCacheOrphansTask().run_batch(make_ctx(FakeGraph()))

    assert result.deleted == 2 and not any(cache.iterdir())
    assert (project / "important.pdf").read_text() == "pdf" and (project / "staging").is_dir()


async def test_the_trash_of_somebody_else_stays(cache: Path) -> None:
    ours, theirs = (cache.parent / layout.TRASH_DIR / name for name in ("0123456789abcdef", "holiday-photos"))
    for folder in (ours, theirs):
        folder.mkdir(parents=True)
        (folder / "a.jpg").write_text("jpg")

    await ConnectorCacheOrphansTask().run_batch(make_ctx(FakeGraph()))

    assert not ours.exists() and (theirs / "a.jpg").read_text() == "jpg"


@pytest.mark.parametrize("left", ["r2/owner.json", "r2/owner.4711.json", ".refused.r1"])
async def test_a_small_file_of_the_cache_does_not_keep_the_other_repositories(cache: Path, left: str) -> None:
    """A clean-up cut short leaves a repository with its owner file only; GitLab marks a project it may not read any more."""
    (cache / DELETED / left).parent.mkdir(exist_ok=True)
    (cache / DELETED / left).write_text("{}")

    result = await ConnectorCacheOrphansTask().run_batch(make_ctx(FakeGraph()))

    assert result.deleted == 2 and not any(cache.iterdir())


async def test_a_graph_that_cannot_be_read_and_a_dry_run_remove_nothing(cache: Path) -> None:
    graph = FakeGraph()
    graph.fail_on = {"get_document"}
    assert (await ConnectorCacheOrphansTask().run_batch(make_ctx(graph))).skipped == 2
    graph.fail_on = set()
    assert (await ConnectorCacheOrphansTask().run_batch(make_ctx(graph, dry_run=True))).deleted == 2
    assert {d.name for d in cache.iterdir()} == {DELETED, OFF}


def test_every_host_runs_it_live() -> None:
    task = ConnectorCacheOrphansTask()
    assert (task.leased, task.default_enabled, task.default_dry_run) == (False, True, False)
