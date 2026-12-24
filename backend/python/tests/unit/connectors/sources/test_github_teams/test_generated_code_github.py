"""CG12 on GitHub: the walk stamp (one full walk after an upgrade or a toggle), nested `.gitattributes` (a cap never refuses the
repository), and the role a code record carries."""
from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.github_teams.repos import ReposSync
from app.modules.parsers.code_parser.gitattributes import (
    MAX_NESTED_GITATTRIBUTES,
    parse_linguist_exclusions,
)
from app.modules.parsers.code_parser.path_policy import (
    BUILTIN_RULES_VERSION,
    PathPolicy,
)
from tests.unit.connectors.sources.test_github_teams.conftest import (
    failed_response,
    make_git_tree,
    make_mock_connector,
    make_repo,
    make_tree_element,
    ok_response,
)

pytestmark = pytest.mark.asyncio


def _filters(*, generated: bool = False, tests: bool = False) -> FilterCollection:
    return FilterCollection.from_dict({
        "generated_files": {"operator": "is", "value": generated, "type": "boolean"},
        "test_files": {"operator": "is", "value": tests, "type": "boolean"},
    })


def _branch(sha: str) -> MagicMock:
    return ok_response(SimpleNamespace(commit=SimpleNamespace(sha=sha)))


def _written_checkpoint(c: MagicMock) -> dict:
    [data] = [k.args[1] for k in c.record_sync_point.update_sync_point.call_args_list if "last_commit_sha" in k.args[1]]
    return data


async def _run(checkpoint: dict, *, generated: bool = False) -> tuple[MagicMock, ReposSync]:
    c = make_mock_connector()
    c.indexing_filters = _filters(generated=generated)
    c.runtime.ds_call.return_value = _branch("same-sha")
    c.record_sync_point.read_sync_point = AsyncMock(return_value=checkpoint)  # the nested-rules point reads as none from it
    sync = ReposSync(c)
    sync._full_sync = AsyncMock(return_value=True)
    sync._incremental_sync = AsyncMock(return_value=True)
    await sync.run(make_repo(repo_id=1))
    return c, sync


async def test_a_checkpoint_from_before_the_stamp_walks_once_and_is_stamped() -> None:
    c, sync = await _run({"last_commit_sha": "same-sha", "default_branch": "main"})
    sync._full_sync.assert_awaited_once()
    assert _written_checkpoint(c)["builtin_rules"] == f"{BUILTIN_RULES_VERSION}:g0"


async def test_a_current_stamp_at_the_same_commit_does_nothing() -> None:
    _c, sync = await _run({"last_commit_sha": "same-sha", "default_branch": "main", "builtin_rules": f"{BUILTIN_RULES_VERSION}:g0"})
    sync._full_sync.assert_not_awaited()
    sync._incremental_sync.assert_not_awaited()


async def test_turning_the_switch_on_walks_once_under_the_new_key() -> None:
    c, sync = await _run(
        {"last_commit_sha": "same-sha", "default_branch": "main", "builtin_rules": f"{BUILTIN_RULES_VERSION}:g0"}, generated=True,
    )
    sync._full_sync.assert_awaited_once()
    assert _written_checkpoint(c)["builtin_rules"] == f"{BUILTIN_RULES_VERSION}:g1"
    assert sync._policy.generated_ok


async def test_a_failed_walk_writes_no_stamp() -> None:
    c = make_mock_connector()
    c.runtime.ds_call.return_value = _branch("same-sha")
    c.record_sync_point.read_sync_point = AsyncMock(return_value={"last_commit_sha": "same-sha", "default_branch": "main"})
    sync = ReposSync(c)
    sync._full_sync = AsyncMock(return_value=False)
    await sync.run(make_repo(repo_id=1))
    assert not [k for k in c.record_sync_point.update_sync_point.call_args_list if "last_commit_sha" in k.args[1]]


# --- nested .gitattributes on a full walk (M20) ----------------------------------------------------------------------------

def _text(text: str) -> MagicMock:
    return ok_response(SimpleNamespace(content=base64.b64encode(text.encode()).decode()))


def _walk(nested: dict[str, MagicMock], files: list[str]) -> tuple[MagicMock, ReposSync]:
    c = make_mock_connector()
    c.indexing_filters = _filters(generated=True)
    tree = make_git_tree([*(make_tree_element(p, sha=f"s-{p}") for p in [*nested, *files])])

    async def ds_call(fn: object, *args: object) -> MagicMock:
        if fn is c.data_source.get_git_tree:
            return ok_response(tree)
        return nested.get(args[2], failed_response(status_code=404))

    c.runtime.ds_call = AsyncMock(side_effect=ds_call)
    sync = ReposSync(c)
    sync._policy = PathPolicy(generated_ok=True)
    sync._prune_deleted_paths = AsyncMock(return_value=True)
    return c, sync


def _persisted(c: MagicMock) -> dict[str, object]:
    return {r.file_path: r for call in c.data_entities_processor.on_new_records.call_args_list for r, _ in call.args[0]
            if getattr(r, "file_path", None)}


async def test_a_nested_file_decides_the_role_of_the_files_below_it() -> None:
    c, sync = _walk({"web/.gitattributes": _text("client.ts linguist-generated\n")}, ["web/api/client.ts", "web/app.ts"])
    assert await sync._full_sync(make_repo(repo_id=1), "head")
    records = _persisted(c)
    assert records["web/api/client.ts"].file_role == "generated"
    assert records["web/app.ts"].file_role == "source"


async def test_more_nested_files_than_the_cap_still_sync_with_a_warning() -> None:
    nested = {f"d{i:03d}/.gitattributes": _text("*.ts linguist-generated\n") for i in range(MAX_NESTED_GITATTRIBUTES + 1)}
    c, sync = _walk(nested, ["d000/a.ts"])
    assert await sync._full_sync(make_repo(repo_id=1), "head")
    assert sync._linguist_complete
    assert any("nested .gitattributes" in str(call.args[0]) for call in sync.logger.warning.call_args_list)
    assert _persisted(c)["d000/a.ts"].file_role == "generated"


async def test_a_nested_file_that_cannot_be_read_holds_the_run_back_for_a_retry() -> None:
    _c, sync = _walk({"web/.gitattributes": failed_response(status_code=500)}, ["web/app.ts"])
    assert not await sync._full_sync(make_repo(repo_id=1), "head")
    assert not sync._linguist_complete


async def test_a_nested_file_gone_since_the_listing_is_absent() -> None:
    c, sync = _walk({"web/.gitattributes": failed_response(status_code=404)}, ["web/app.ts"])
    assert await sync._full_sync(make_repo(repo_id=1), "head")
    assert "web/app.ts" in _persisted(c)


# --- the record's role (M18, M21) --------------------------------------------------------------------------------------------

def _record(path: str, *, rules: str = "", tests_on: bool = False):  # noqa: ANN202
    sync = ReposSync(make_mock_connector())
    sync._policy = PathPolicy(linguist=parse_linguist_exclusions(rules), generated_ok=True)
    return sync._build_code_file_record(make_repo(repo_id=1), path, "sha", True, tests_on)


async def test_a_linguist_generated_path_is_recorded_as_generated() -> None:
    assert _record("api/client.ts", rules="api/client.ts linguist-generated\n").file_role == "generated"


async def test_an_unset_mark_records_a_generated_looking_path_as_source() -> None:
    assert _record("api/user.pb.go", rules="*.pb.go -linguist-generated\n").file_role == "source"


async def test_a_generated_file_under_tests_follows_the_test_switch() -> None:
    off = _record("tests/fixtures/generated/x_pb2.py")
    assert off.file_role == "generated" and off.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
    on = _record("tests/fixtures/generated/x_pb2.py", tests_on=True)
    assert on.indexing_status != ProgressStatus.AUTO_INDEX_OFF.value
