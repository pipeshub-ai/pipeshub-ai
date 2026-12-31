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
from tests.support.log_capture import assert_not_logged_mock, warnings_of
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


def _walk(nested: dict[str, MagicMock], files: list[str], *, generated: bool = True) -> tuple[MagicMock, ReposSync]:
    c = make_mock_connector()
    c.indexing_filters = _filters(generated=generated)
    tree = make_git_tree([*(make_tree_element(p, sha=f"s-{p}") for p in [*nested, *files])])

    async def ds_call(fn: object, *args: object) -> MagicMock:
        if fn is c.data_source.get_git_tree:
            return ok_response(tree)
        return nested.get(args[2], failed_response(status_code=404))

    c.runtime.ds_call = AsyncMock(side_effect=ds_call)
    sync = ReposSync(c)
    sync._policy = PathPolicy(generated_ok=generated)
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
    assert any("nested .gitattributes" in str(call.args[0]) for call in warnings_of(sync.logger))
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


# --- F1: a generated file with no grammar gets no record, whatever the switch ------------------------------------------------

async def test_a_generated_data_or_text_file_is_not_kept_with_the_switch_on() -> None:
    on = PathPolicy(generated_ok=True)
    assert not on.keeps_file("generated/openapi.json") and not on.keeps_file("generated/README.md")
    assert on.keeps_file("generated/client.go")
    marked = PathPolicy(linguist=parse_linguist_exclusions("docs/** linguist-generated\n"), generated_ok=True)
    assert not marked.keeps_file("docs/api.md") and marked.keeps_file("docs/api.ts")
    assert PathPolicy(generated_ok=True).keeps_file("api/openapi.json")  # not generated: as before


async def test_a_walk_with_the_switch_on_writes_no_record_for_generated_data_files() -> None:
    c, sync = _walk({"web/.gitattributes": _text("*.md linguist-generated\n")},
                    ["web/a.md", "generated/openapi.json", "generated/client.go", "web/app.ts"])
    assert await sync._full_sync(make_repo(repo_id=1), "head")
    assert set(_persisted(c)) - {"web/.gitattributes"} == {"generated/client.go", "web/app.ts"}, set(_persisted(c))


# --- F2: an edited nested .gitattributes is read again (N21) ------------------------------------------------------------------

async def test_incremental_refresh_rereads_a_modified_nested_gitattributes() -> None:
    """Reviewer probe: a path with no known sha is read, never kept as stored."""
    c = make_mock_connector()
    c.runtime.ds_call = AsyncMock(return_value=_text("*.ts linguist-generated\n"))
    sync = ReposSync(c)
    sync._root_linguist = parse_linguist_exclusions("")
    sync._policy = PathPolicy(generated_ok=True)
    sync._nested = {"web/.gitattributes": {"sha": "old", "text": ""}}
    assert await sync._refresh_nested(make_repo(repo_id=1), "to", {"web/.gitattributes": None}, whole=False)
    assert sync._nested["web/.gitattributes"]["text"] == "*.ts linguist-generated\n"
    assert sync._policy.linguist.generated("web/a.ts")


async def test_an_incremental_sync_that_edits_a_nested_file_judges_the_delta_with_its_new_text() -> None:
    c = make_mock_connector()
    c.indexing_filters = _filters(generated=True)
    c.runtime.ds_call = AsyncMock(return_value=_text("*.ts linguist-generated\n"))
    sync = ReposSync(c)
    sync._root_linguist = parse_linguist_exclusions("")
    sync._policy = PathPolicy(generated_ok=True)
    sync._nested = {"web/.gitattributes": {"sha": "old", "text": ""}}
    sync.git.delta = AsyncMock(return_value=({}, {}, {"web/.gitattributes": "new", "web/a.ts": "s2"}))
    seen: list[bool] = []

    def judge(deletes, adds, modifies, renames):  # noqa: ANN202
        seen.append(sync._policy.linguist.generated("web/a.ts"))
        return {}, {}, {}, []

    sync._drop_excluded_changes = judge
    await sync._incremental_sync(make_repo(repo_id=1), "from", "to")
    assert seen == [True]
    assert sync._nested["web/.gitattributes"] == {"sha": "new", "text": "*.ts linguist-generated\n"}
    # Files the commit did not touch may now be kept, dropped or re-roled: the checkpoint is not stamped, so the next run walks.
    assert not sync._rules_settled


async def test_an_incremental_sync_whose_nested_file_reads_the_same_keeps_the_stamp() -> None:
    c = make_mock_connector()
    c.indexing_filters = _filters(generated=True)
    c.runtime.ds_call = AsyncMock(return_value=_text("*.ts linguist-generated\n"))
    sync = ReposSync(c)
    sync._root_linguist = parse_linguist_exclusions("")
    sync._policy = PathPolicy(generated_ok=True)
    sync._nested = {"web/.gitattributes": {"sha": "old", "text": "*.ts linguist-generated\n"}}
    sync.git.delta = AsyncMock(return_value=({}, {}, {"web/.gitattributes": "new"}))
    sync._drop_excluded_changes = lambda *changes: ({}, {}, {}, [])
    await sync._incremental_sync(make_repo(repo_id=1), "from", "to")
    assert sync._rules_settled


async def test_an_incremental_refresh_keeps_the_count_cap_on_the_whole_set() -> None:
    c = make_mock_connector()
    c.runtime.ds_call = AsyncMock(return_value=_text("*.ts linguist-generated\n"))
    sync = ReposSync(c)
    sync._root_linguist = parse_linguist_exclusions("")
    sync._policy = PathPolicy(generated_ok=True)
    sync._nested = {f"d{i:03d}/.gitattributes": {"sha": f"s{i}", "text": "*.ts linguist-generated\n"}
                    for i in range(MAX_NESTED_GITATTRIBUTES)}
    assert await sync._refresh_nested(make_repo(repo_id=1), "to", {"zz/.gitattributes": "new"}, whole=False)
    assert len(sync._nested) == MAX_NESTED_GITATTRIBUTES
    assert "zz/.gitattributes" not in sync._nested  # past the cap, as a full walk would leave it


async def test_a_failed_save_of_the_nested_rules_leaves_memory_as_stored_so_the_fallback_saves_them() -> None:
    c = make_mock_connector()
    c.runtime.ds_call = AsyncMock(return_value=_text("*.ts linguist-generated\n"))
    c.record_sync_point.update_sync_point = AsyncMock(side_effect=[RuntimeError("store down"), None])
    sync = ReposSync(c)
    sync._root_linguist = parse_linguist_exclusions("")
    sync._policy = PathPolicy(generated_ok=True)
    sync._nested = {"web/.gitattributes": {"sha": "old", "text": ""}}
    repo = make_repo(repo_id=1)
    assert not await sync._refresh_nested(repo, "to", {"web/.gitattributes": "new"}, whole=False)
    assert sync._nested == {"web/.gitattributes": {"sha": "old", "text": ""}}
    # The same run's full-sync fallback finds the new sha unsaved and writes it.
    assert await sync._refresh_nested(repo, "to", {"web/.gitattributes": "new"}, whole=True)
    assert c.record_sync_point.update_sync_point.await_count == 2
    assert sync._nested["web/.gitattributes"] == {"sha": "new", "text": "*.ts linguist-generated\n"}


async def test_a_refusal_judged_before_newer_nested_rules_apply_is_not_remembered() -> None:
    c = make_mock_connector()
    sync = ReposSync(c)
    sync._policy = PathPolicy()
    sync._rules_settled = False  # the listing learnt nested rules it did not judge by
    await sync._refuse(make_repo(repo_id=1), "sha", "an Include entry matches nothing")
    c.record_sync_point.update_sync_point.assert_not_awaited()


async def test_a_git_walk_reads_a_nested_file_whose_blob_changed_and_only_that_one() -> None:
    c = make_mock_connector()
    c.runtime.ds_call = AsyncMock(return_value=_text("*.ts linguist-generated\n"))
    sync = ReposSync(c)
    sync._policy = PathPolicy(generated_ok=True)
    sync._nested = {"web/.gitattributes": {"sha": "old", "text": ""}, "lib/.gitattributes": {"sha": "same", "text": "x -text\n"}}
    await sync._learn_nested(make_repo(repo_id=1), "head", {"web/.gitattributes": "new", "lib/.gitattributes": "same"})
    assert c.runtime.ds_call.await_count == 1
    assert sync._nested["web/.gitattributes"] == {"sha": "new", "text": "*.ts linguist-generated\n"}
    assert not sync._rules_settled  # learned after a streamed listing: the next run walks with it


def test_the_git_listing_records_each_nested_gitattributes_blob_sha_even_when_the_policy_drops_it() -> None:
    from app.connectors.sources.github_teams.git_source import (
        ListingCounts,
        index_listing,
    )
    from harness_core.repos import git_cli

    index, counts = MagicMock(), ListingCounts()
    entries = [git_cli.TreeEntry(b"100644", b"blob", b"a" * 40, b"web/.gitattributes"),
               git_cli.TreeEntry(b"100644", b"blob", b"b" * 40, b"web/app.ts")]
    list(index_listing(iter(entries), index, lambda p: not p.endswith(b".gitattributes"), counts))
    assert counts.nested_gitattributes == {"web/.gitattributes": "a" * 40}


# --- F8: a nested file that never reads stops holding the repository back ------------------------------------------------

async def test_a_nested_file_that_fails_every_read_is_judged_without_its_rules_after_three_runs() -> None:
    c = make_mock_connector()
    c.runtime.ds_call = AsyncMock(return_value=failed_response(error="boom secret-ish", status_code=500))
    sync = ReposSync(c)
    sync._policy = PathPolicy(generated_ok=True)
    repo = make_repo(repo_id=1)
    results = [await sync._refresh_nested(repo, "head", {"web/.gitattributes": "s1"}, whole=True) for _ in range(3)]
    assert results == [False, False, True]
    assert sync._nested["web/.gitattributes"]["failures"] == 3
    assert any("could not be read" in str(call.args[0]) and 3 in call.args for call in warnings_of(sync.logger))
    assert_not_logged_mock(sync.logger, "boom secret-ish")  # the read's error text is not logged
    # Settled on that sha: the next run does not read it again until it changes.
    assert await sync._refresh_nested(repo, "head", {"web/.gitattributes": "s1"}, whole=True)
    assert c.runtime.ds_call.await_count == 3


# --- F3 / OQ-12 interim (b): with the switch off nested rules never remove a record -------------------------------------------

def _rec(sync: ReposSync, path: str):  # noqa: ANN202
    return sync._build_code_file_record(make_repo(repo_id=1), path, "sha", True, True)


async def test_with_the_switch_off_nested_rules_hold_back_only_records_not_yet_stored() -> None:
    """The parity list of what nested rules do with the switch off: a file they mark vendored or generated keeps its stored
    record (kept by the walk, so never pruned, and updated), and a new one under the mark gets none."""
    c = make_mock_connector()
    c.indexing_filters = _filters(generated=False)
    sync = ReposSync(c)
    sync._policy = PathPolicy()
    sync._nested = {"ext/.gitattributes": {"sha": "s", "text": "* linguist-vendored\n"},
                    "proto/.gitattributes": {"sha": "t", "text": "*.go linguist-generated\n"}}
    sync._apply_nested(make_repo(repo_id=1))
    for path in ("ext/old.go", "ext/new.go", "proto/old.go", "proto/new.go"):
        assert sync._keeps_file(path)  # never removed by a walk's prune or an incremental exclusion
    stored = {_rec(sync, "ext/old.go").external_record_id, _rec(sync, "proto/old.go").external_record_id}
    c.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=lambda _c, ext: MagicMock() if ext in stored else None)
    batch = [_rec(sync, p) for p in ("ext/old.go", "ext/new.go", "proto/old.go", "proto/new.go", "src/app.go")]
    assert await sync._process_records(batch)
    assert set(_persisted(c)) == {"ext/old.go", "proto/old.go", "src/app.go"}


async def test_with_the_switch_on_a_nested_generated_file_is_kept_as_generated() -> None:
    c = make_mock_connector()
    c.indexing_filters = _filters(generated=True)
    sync = ReposSync(c)
    sync._policy = PathPolicy(generated_ok=True)
    sync._nested = {"proto/.gitattributes": {"sha": "t", "text": "*.go linguist-generated\n"}}
    sync._apply_nested(make_repo(repo_id=1))
    assert sync._new_only is None and sync._keeps_file("proto/user.go")
    assert _rec(sync, "proto/user.go").file_role == "generated"  # indexed symbols-only, not deleted
    assert await sync._process_records([_rec(sync, "proto/user.go")])
    assert "proto/user.go" in _persisted(c)
    c.data_entities_processor.get_records_by_external_ids.assert_not_awaited()


async def test_with_the_switch_off_a_rename_of_a_file_never_stored_into_a_held_back_path_adds_nothing() -> None:
    """A move whose source has no record is an add: one only a nested mark refuses is dropped; a stored record still moves."""
    c = make_mock_connector()
    sync = ReposSync(c)
    sync._policy = PathPolicy()
    sync._nested = {"ext/.gitattributes": {"sha": "s", "text": "* linguist-vendored\n"}}
    sync._apply_nested(make_repo(repo_id=1))
    sync._ensure_folder_records_for_paths = AsyncMock(return_value=True)
    stored = {_rec(sync, "src/kept.go").external_record_id}
    c.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=lambda _c, ext: MagicMock() if ext in stored else None)
    renames = [("src/old.go", "ext/new.go", "s1"), ("src/kept.go", "ext/kept.go", "s2"), ("src/a.go", "src/b.go", "s3")]
    assert await sync._apply_code_renames(make_repo(repo_id=1), renames)
    [moves] = c.data_entities_processor.on_records_moved.call_args.args
    assert [r.file_path for _old, r, _ in moves] == ["ext/kept.go", "src/b.go"]


async def test_a_failed_lookup_writes_nothing_of_the_batch() -> None:
    c = make_mock_connector()
    sync = ReposSync(c)
    sync._policy = PathPolicy()
    sync._nested = {"ext/.gitattributes": {"sha": "s", "text": "* linguist-vendored\n"}}
    sync._apply_nested(make_repo(repo_id=1))
    c.data_entities_processor.get_records_by_external_ids = AsyncMock(side_effect=RuntimeError("graph down"))
    assert not await sync._process_records([_rec(sync, "ext/a.go")])
    c.data_entities_processor.on_new_records.assert_not_awaited()
