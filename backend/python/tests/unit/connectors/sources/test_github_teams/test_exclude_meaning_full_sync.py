"""Saved Exclude entries that a newer matcher reads differently owe one full sync, which removes the records they now exclude.

``web_tests`` used to exclude only a folder of that name; read the way git does it excludes everything below it. An incremental sync looks at the
files a commit touches, so without the walk the records under ``web_tests/`` would stay searchable, frozen at their old content.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey
from app.connectors.sources.github_teams.repos import ReposSync
from app.modules.parsers.code_parser.gitattributes import LinguistExclusions
from app.modules.parsers.code_parser.path_policy import (
    EXCLUDE_MEANING_VERSION,
    exclude_meaning_stale,
)
from app.modules.parsers.code_parser.path_policy import PathPolicy as _PathPolicy
from app.modules.parsers.code_parser.path_policy import rules_key as _rules_key
from tests.unit.connectors.sources.test_github_teams.conftest import (
    make_mock_connector,
    make_repo,
    ok_response,
)
from tests.unit.connectors.sources.test_github_teams.test_repos import _inventory

_RULES = _rules_key(_PathPolicy())  # a checkpoint written under this build's built-in rules (one walk owed otherwise)

pytestmark = pytest.mark.anyio

HEAD = "head"


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _excludes(*values: str) -> FilterCollection:
    return FilterCollection.model_validate({"filters": [{
        "key": SyncFilterKey.EXCLUDE_PATHS.value, "type": "list", "operator": "in", "value": list(values),
    }]})


def _tree(*paths: str) -> SimpleNamespace:
    return SimpleNamespace(truncated=False, tree=[SimpleNamespace(path=p, type="blob", sha=f"s{i}", size=1) for i, p in enumerate(paths)])


def _connector(checkpoint: dict, excludes: tuple[str, ...]) -> tuple:
    c = make_mock_connector()
    c.sync_filters = _excludes(*excludes) if excludes else None

    async def ds_call(method: object, *args: object) -> object:
        name = getattr(method, "_mock_name", "") or getattr(method, "__name__", "")
        if "git_tree" in str(name):
            return ok_response(_tree("src/a.py", "web_tests/t.py"))
        return ok_response(SimpleNamespace(commit=SimpleNamespace(sha=HEAD)))

    c.runtime.ds_call = AsyncMock(side_effect=ds_call)
    c.record_sync_point.read_sync_point = AsyncMock(return_value=checkpoint)
    c.record_sync_point.update_sync_point = AsyncMock()
    sync = ReposSync(c)
    sync._load_linguist_exclusions = AsyncMock(return_value=LinguistExclusions())
    sync._persist_tree_entries = AsyncMock(return_value=(True, 0, 1))
    sync._list_code_records_by_path = _inventory({"src/a.py": "rec-a", "web_tests/t.py": "rec-t", "web_tests": "rec-wt"})
    return c, sync


_UNCHANGED = {"builtin_rules": _RULES, "last_commit_sha": HEAD, "synced_branch": "main"}


async def test_a_checkpoint_from_before_the_new_reading_is_walked_in_full_and_the_stale_records_go() -> None:
    c, sync = _connector(dict(_UNCHANGED), ("web_tests",))  # no exclude_meaning in it: written before the matcher was exact
    sync._full_sync = ReposSync._full_sync.__get__(sync)

    assert await sync.run(make_repo(default_branch="main")) is True

    deleted = c.data_entities_processor.on_records_deleted_cascade.call_args.args[0]
    assert sorted(deleted) == ["rec-t", "rec-wt"]
    written = [call.args[1] for call in c.record_sync_point.update_sync_point.await_args_list]
    assert any(d.get("exclude_meaning") == EXCLUDE_MEANING_VERSION for d in written)


async def test_a_repository_already_synced_under_this_reading_is_left_alone() -> None:
    c, sync = _connector({**_UNCHANGED, "exclude_meaning": EXCLUDE_MEANING_VERSION}, ("web_tests",))
    sync._full_sync = AsyncMock(return_value=True)

    assert await sync.run(make_repo(default_branch="main")) is True

    sync._full_sync.assert_not_awaited()
    c.data_entities_processor.on_records_deleted_cascade.assert_not_called()


async def test_a_repository_with_no_exclude_entries_is_not_walked_for_it() -> None:
    _, sync = _connector(dict(_UNCHANGED), ())
    sync._full_sync = AsyncMock(return_value=True)

    assert await sync.run(make_repo(default_branch="main")) is True

    sync._full_sync.assert_not_awaited()


def test_the_rule() -> None:
    assert exclude_meaning_stale(("a/",), None) and exclude_meaning_stale(("a/",), 1)
    assert not exclude_meaning_stale(("a/",), EXCLUDE_MEANING_VERSION)
    assert not exclude_meaning_stale((), None)
