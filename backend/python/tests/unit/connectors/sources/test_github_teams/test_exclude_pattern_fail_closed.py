"""A stored Exclude Paths entry that cannot be compiled stops the repository before any read or write (R3-8).

Dropping it would index what the admin excluded (often a privacy control), so the repository fails visibly and its
records are kept; the other repositories and the other entries are unaffected.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey
from app.connectors.sources.github_teams.repos import ReposSync
from tests.unit.connectors.sources.test_github_teams.conftest import (
    make_mock_connector,
    make_repo,
    ok_response,
)

pytestmark = pytest.mark.anyio


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _excludes(*values: str) -> FilterCollection:
    return FilterCollection.model_validate({"filters": [{
        "key": SyncFilterKey.EXCLUDE_PATHS.value, "type": "list", "operator": "in", "value": list(values),
    }]})


def _sync(c: MagicMock) -> ReposSync:
    sync = ReposSync(c)
    sync._full_sync = AsyncMock(return_value=True)
    sync._incremental_sync = AsyncMock(return_value=True)
    sync._load_linguist_exclusions = AsyncMock(return_value=None)
    return sync


def _connector(values: tuple[str, ...]) -> MagicMock:
    c = make_mock_connector()
    c.sync_filters = _excludes(*values)
    c.runtime.ds_call = AsyncMock(return_value=ok_response(SimpleNamespace(commit=SimpleNamespace(sha="head"))))
    c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
    c.record_sync_point.update_sync_point = AsyncMock()
    return c


async def test_an_uncompilable_entry_fails_the_repository_before_any_write() -> None:
    c = _connector(("secrets/", "[z-a]/x"))
    sync = _sync(c)

    assert await sync.run(make_repo(default_branch="main")) is False

    sync._full_sync.assert_not_awaited()
    sync._incremental_sync.assert_not_awaited()
    # Before anything is READ too (QA-GH2D0-7d): no branch lookup, no .gitattributes, no checkpoint.
    c.runtime.ds_call.assert_not_awaited()
    sync._load_linguist_exclusions.assert_not_awaited()
    c.record_sync_point.read_sync_point.assert_not_awaited()
    c.record_sync_point.update_sync_point.assert_not_awaited()
    c.data_entities_processor.on_new_records.assert_not_called()
    c.data_entities_processor.on_records_deleted_cascade.assert_not_called()
    assert "[z-a]/x" in str(c.logger.error.call_args)


async def test_the_notice_the_owner_reads_names_the_entry_to_fix() -> None:
    c = _connector(("secrets/", "[z-a]/x"))

    assert await _sync(c).run(make_repo(default_branch="main")) is False

    assert len(c.run_state.problems) == 1
    assert "[z-a]/x" in c.run_state.problems[0] and "Exclude Paths" in c.run_state.problems[0]
    await _sync(c).run(make_repo(default_branch="main"))  # the next repository fails the same way: one notice, not one per repository
    assert len(c.run_state.problems) == 1


async def test_without_the_bad_entry_the_same_repository_syncs() -> None:
    c = _connector(("secrets/",))
    sync = _sync(c)

    assert await sync.run(make_repo(default_branch="main")) is True

    sync._full_sync.assert_awaited_once()


async def test_a_readable_but_not_exact_entry_still_syncs_and_is_named_once() -> None:
    c = _connector(("a[[:digit:]]b",))
    sync = _sync(c)

    assert await sync.run(make_repo(default_branch="main")) is True

    assert "a[[:digit:]]b" in str(c.logger.warning.call_args_list)
