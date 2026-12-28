"""How ReposSync.run uses pins and include entries: the commit synced, the checkpoint, the applying marker, the guards,
and the ref outside a run. The commit graph is a real one (tests/support/fake_github_git.py)."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.registry.code_repo_entries import code_pin_for
from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey
from app.connectors.sources.github.connector import GithubConnector
from app.connectors.sources.github_teams.pins import PinError
from app.connectors.sources.github_teams.repos import ReposSync
from app.modules.parsers.code_parser.path_policy import (
    EXCLUDE_MEANING_VERSION,
    PathPolicy,
)
from app.modules.parsers.code_parser.path_policy import PathPolicy as _PathPolicy
from app.modules.parsers.code_parser.path_policy import rules_key as _rules_key
from tests.support.fake_github_git import FakeGitRepo
from tests.support.log_capture import assert_not_logged, logged_line
from tests.unit.connectors.sources.test_github_teams.conftest import (
    failed_response,
    make_mock_connector,
    make_repo,
    ok_response,
)

_RULES = _rules_key(_PathPolicy())  # a checkpoint written under this build's built-in rules (one walk owed otherwise)

pytestmark = pytest.mark.anyio

A, B, C = "a" * 40, "b" * 40, "c" * 40


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _real_logger(c: MagicMock) -> MagicMock:
    """The run logs to a real logger whose records the test reads, not to a mock whose call arguments it stringifies: the level and the
    rendered message of a refusal are then what the assertions see."""
    handler = _Records()
    # Built directly, not by ``logging.getLogger``: that would register a named logger (and keep its handler and records) in the process for good.
    # This one lives and dies with the connector the test owns.
    logger = logging.Logger(f"pin-and-include-runs-{id(c)}", logging.DEBUG)
    logger.addHandler(handler)
    c.logger = logger
    c._log_records = handler
    return c


def _refusals(c: MagicMock) -> str:
    """The text of the ERROR records the run logged."""
    return "\n".join(r.getMessage() for r in c._log_records.records if r.levelno == logging.ERROR)


def _filters(*, pins: list[str] | None = None, includes: list[str] | None = None, excludes: list[str] | None = None) -> FilterCollection:
    rows = []
    for key, values in ((SyncFilterKey.PINNED_REVISIONS, pins), (SyncFilterKey.INCLUDE_PATHS, includes), (SyncFilterKey.EXCLUDE_PATHS, excludes)):
        if values is not None:
            rows.append({"key": key.value, "type": "list", "operator": "in", "value": values})
    return FilterCollection.model_validate({"filters": rows})


def _git() -> FakeGitRepo:
    git = FakeGitRepo()
    git.commit(A)
    git.commit(B, A)
    git.commit(C, B)
    git.refs["heads/main"] = ("commit", C)
    git.refs["tags/v1"] = ("commit", A)
    git.refs["tags/v2"] = ("commit", B)
    return git


def _connector(git: FakeGitRepo, filters: FilterCollection | None, checkpoint: dict | None = None) -> MagicMock:
    c = make_mock_connector()
    git.wire(c)
    c.sync_filters = filters
    c.data_source.get_branch = AsyncMock(return_value=ok_response(SimpleNamespace(commit=SimpleNamespace(sha=C))))
    store: dict[str, dict] = {}

    async def read(key: str) -> dict | None:
        if "-code-repository" in key and checkpoint is not None and key not in store:
            store[key] = dict(checkpoint)  # seeded once: reads and writes then share one store, as the real sync point does
        return store.get(key)

    async def update(key: str, data: dict) -> None:
        store[key] = {**store.get(key, {}), **data}

    c.record_sync_point.read_sync_point = AsyncMock(side_effect=read)
    c.record_sync_point.update_sync_point = AsyncMock(side_effect=update)

    async def delete(key: str) -> None:
        store.pop(key, None)

    c.record_sync_point.delete_sync_point = AsyncMock(side_effect=delete)
    c._store = store
    return c


def _sync(c: MagicMock) -> ReposSync:
    sync = ReposSync(_real_logger(c))
    sync._full_sync = AsyncMock(return_value=True)
    sync._incremental_sync = AsyncMock(return_value=True)
    sync._load_linguist_exclusions = AsyncMock(return_value=None)
    sync._record_synced_commit = AsyncMock()
    return sync


def _checkpoint(c: MagicMock, repo_id: int = 1001) -> dict:
    return next(v for k, v in c._store.items() if f"{repo_id}-code-repository" in k)


class TestPinnedRuns:
    async def test_a_tag_pin_syncs_the_tags_commit_and_never_reads_the_branch(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets@v1"]))
        sync = _sync(c)

        assert await sync.run(make_repo()) is True

        sync._full_sync.assert_awaited_once()
        assert sync._full_sync.await_args.args[1] == A
        c.data_source.get_branch.assert_not_awaited()
        assert _checkpoint(c)["last_commit_sha"] == A and _checkpoint(c)["default_branch"] == "pin:v1"

    async def test_a_pin_on_an_empty_repository_is_a_failed_run_not_nothing_to_sync(self) -> None:
        """An unpinned empty repository is nothing to sync (a clean True). A pin names a commit or tag that must exist, so on a repository with
        no commit it is a failure: the run returns False, the project reports the repository as "did not sync completely", and nothing is
        pruned. The repository is modelled as GitHub answers for one with no commit: 404 for its branch and 409 "Git Repository is empty" for
        its commits. A refused pin never asks whether the repository is empty (that question belongs to the branch path), and a read of its
        ref outside a run fails closed too."""
        c = _connector(FakeGitRepo(), _filters(pins=["acme/widgets@v1"]))
        c.data_source.get_branch = AsyncMock(return_value=failed_response("Branch not found", status_code=404))
        c.data_source.list_commits_first_and_last = AsyncMock(return_value=failed_response("Git Repository is empty.", status_code=409))
        sync = _sync(c)
        sync._is_empty = AsyncMock(return_value=True)

        assert await sync.run(make_repo()) is False

        sync._is_empty.assert_not_awaited()
        c.data_source.list_commits_first_and_last.assert_not_awaited()
        sync._full_sync.assert_not_awaited()
        sync._incremental_sync.assert_not_awaited()
        assert not c._store
        with pytest.raises(PinError):
            await ReposSync(c).ref_of(make_repo())

    async def test_the_branch_moving_on_changes_nothing_for_a_pinned_repository(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets@v1"]), checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1"})
        sync = _sync(c)

        assert await sync.run(make_repo()) is True

        sync._full_sync.assert_not_awaited()
        sync._incremental_sync.assert_not_awaited()

    async def test_moving_the_pin_syncs_the_difference_between_the_two_commits(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets@v2"]), checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1"})
        sync = _sync(c)

        assert await sync.run(make_repo()) is True

        sync._incremental_sync.assert_awaited_once()
        assert sync._incremental_sync.await_args.args[1:] == (A, B)
        sync._full_sync.assert_not_awaited()
        assert _checkpoint(c)["default_branch"] == "pin:v2"

    @pytest.mark.parametrize("filters", [{"includes": ["acme/widgets:chrome/"]}, {"excludes": ["docs/"]}], ids=["include", "exclude"])
    async def test_moving_the_pin_under_path_filters_takes_a_guarded_full_listing_not_the_difference(self, filters: dict) -> None:
        """A difference sync has no "selects nothing" guard: moved to a commit that lacks the included folder it deleted every record under it,
        where a full listing refuses and removes nothing."""
        git = _git()
        # The checkpoint is already under the current reading of Exclude entries, so only the move itself can ask for the full listing.
        c = _connector(
            git, _filters(pins=["acme/widgets@v2"], **filters),
            checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1", "exclude_meaning": EXCLUDE_MEANING_VERSION},
        )
        sync = _sync(c)

        assert await sync.run(make_repo()) is True

        sync._full_sync.assert_awaited_once()
        assert sync._full_sync.await_args.args[1] == B
        sync._incremental_sync.assert_not_awaited()
        assert _checkpoint(c)["default_branch"] == "pin:v2"

    async def test_a_pinned_tag_moved_upstream_under_an_include_takes_the_guarded_listing(self) -> None:
        """The label ``pin:v1`` is unchanged but the tag now names another commit (a force-moved tag): the same unguarded delete otherwise."""
        git = _git()
        git.refs["tags/v1"] = ("commit", B)  # v1 was A when the checkpoint was written
        c = _connector(
            git, _filters(pins=["acme/widgets@v1"], includes=["acme/widgets:chrome/"]),
            checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1"},
        )
        sync = _sync(c)
        assert await sync.run(make_repo()) is True
        sync._full_sync.assert_awaited_once()
        sync._incremental_sync.assert_not_awaited()

    async def test_a_pinned_tag_moved_upstream_without_path_filters_syncs_the_difference(self) -> None:
        git = _git()
        git.refs["tags/v1"] = ("commit", B)
        c = _connector(git, _filters(pins=["acme/widgets@v1"]), checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1"})
        sync = _sync(c)
        assert await sync.run(make_repo()) is True
        sync._incremental_sync.assert_awaited_once()
        sync._full_sync.assert_not_awaited()

    async def test_a_refused_move_under_an_include_keeps_the_checkpoint_and_deletes_nothing(self) -> None:
        git = _git()
        c = _connector(
            git, _filters(pins=["acme/widgets@v2"], includes=["acme/widgets:chrome/"]),
            checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1"},
        )
        sync = _sync(c)
        sync._full_sync = AsyncMock(return_value=False)  # the guard refused: chrome/ selects no file at v2
        assert await sync.run(make_repo()) is False
        sync._incremental_sync.assert_not_awaited()
        assert _checkpoint(c)["last_commit_sha"] == A and _checkpoint(c)["default_branch"] == "pin:v1"

    async def test_a_move_to_the_same_commit_under_path_filters_needs_no_listing(self) -> None:
        git = _git()
        git.refs["tags/v1b"] = ("commit", A)
        c = _connector(
            git, _filters(pins=["acme/widgets@v1b"], includes=["acme/widgets:chrome/"]),
            checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1", "included": ["chrome/"]},
        )
        sync = _sync(c)
        assert await sync.run(make_repo()) is True
        sync._full_sync.assert_not_awaited()
        sync._incremental_sync.assert_not_awaited()

    async def test_a_pin_that_cannot_be_applied_keeps_the_records_and_reads_nothing_else(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets@v9"]), checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1"})
        sync = _sync(c)

        assert await sync.run(make_repo()) is False

        sync._full_sync.assert_not_awaited()
        sync._incremental_sync.assert_not_awaited()
        c.data_source.get_branch.assert_not_awaited()  # never falls back to the branch head
        assert "v9" in _refusals(c)
        # one bump before the lookup and one after the refusal: a lookup begun before either may not store its answer
        assert sync._tag_generation[(1001, "v9")] == 2

    async def test_a_repository_without_an_entry_follows_its_branch_whatever_its_neighbours_pin(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/other#77@v1"]))
        sync = _sync(c)

        assert await sync.run(make_repo(repo_id=1001)) is True

        assert sync._full_sync.await_args.args[1] == C
        c.data_source.get_branch.assert_awaited_once()

    async def test_the_pin_follows_a_renamed_repository_by_id(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["old/name#1001@v1"]))
        sync = _sync(c)

        await sync.run(make_repo(repo_id=1001, owner_login="new", name="name"))

        assert sync._full_sync.await_args.args[1] == A


class TestApplyingMarker:
    async def test_the_marker_is_written_before_the_difference_is_applied_and_cleared_after(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets@v2"]), checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1"})
        sync = _sync(c)
        order: list[str] = []
        sync._incremental_sync = AsyncMock(side_effect=lambda *a: order.append("apply") or True)
        real = c.record_sync_point.update_sync_point.side_effect

        async def update(key: str, data: dict) -> None:
            order.append("marker" if data.get("applying") else "checkpoint")
            await real(key, data)

        c.record_sync_point.update_sync_point = AsyncMock(side_effect=update)

        await sync.run(make_repo())

        assert order == ["marker", "apply", "checkpoint"]
        assert _checkpoint(c)["applying"] is None

    async def test_a_failed_difference_leaves_the_marker_and_the_next_run_syncs_in_full_even_at_the_old_pin(self) -> None:
        git = _git()
        # A checkpoint at A under pin v1; the admin moves the pin to v2 and the run fails after writing some records.
        c2 = _connector(git, _filters(pins=["acme/widgets@v2"]), checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1"})
        s2 = _sync(c2)
        s2._incremental_sync = AsyncMock(return_value=False)
        s2._full_sync = AsyncMock(return_value=False)
        assert await s2.run(make_repo()) is False
        assert (_checkpoint(c2)["applying"], _checkpoint(c2)["applying_label"]) == (B, "pin:v2")
        assert _checkpoint(c2)["last_commit_sha"] == A  # the marker write merged into the checkpoint: the commit it says is still A, not advanced
        assert _checkpoint(c2)["default_branch"] == "pin:v1"
        # The pin goes back to A: same commit and label as the checkpoint says, but the index is a mix of A and B. The same store is used.
        c2.sync_filters = _filters(pins=["acme/widgets@v1"])
        s3 = _sync(c2)
        assert await s3.run(make_repo()) is True
        s3._full_sync.assert_awaited_once()  # not "unchanged; skipping"
        s3._incremental_sync.assert_not_awaited()
        assert _checkpoint(c2)["applying"] is None

    async def test_a_null_marker_reads_as_clean(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets@v1"]), checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1", "applying": None})
        sync = _sync(c)
        assert await sync.run(make_repo()) is True
        sync._full_sync.assert_not_awaited()


class TestIncludeRuns:
    async def test_an_include_entry_narrows_the_policy_and_is_remembered_in_the_checkpoint(self) -> None:
        git = _git()
        c = _connector(git, _filters(includes=["acme/widgets#1001:src/"]))
        sync = _sync(c)

        await sync.run(make_repo())

        assert sync._policy.include_specs == ("src/",)
        assert _checkpoint(c)["included"] == ["src/"]

    async def test_a_removed_include_list_widens_the_repository_by_one_guarded_listing(self) -> None:
        """The admin removed the entries: the repository returns to its whole file set. Saving does not delete the checkpoint, so this
        is what a removal looks like to the run, and the checkpoint stops naming entries once the listing ends clean."""
        git = _git()
        c = _connector(git, _filters(), checkpoint={"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "main", "included": ["src/"], "exclude_meaning": EXCLUDE_MEANING_VERSION})
        sync = _sync(c)

        assert await sync.run(make_repo()) is True

        sync._full_sync.assert_awaited_once()
        assert _checkpoint(c)["included"] is None


def _tree(*paths: str) -> SimpleNamespace:
    return SimpleNamespace(truncated=False, tree=[SimpleNamespace(path=p, type="blob", sha=f"s{i}", size=1) for i, p in enumerate(paths)])


async def _full(c: MagicMock, paths: tuple[str, ...]) -> tuple[bool, ReposSync]:
    sync = ReposSync(_real_logger(c))
    sync._load_linguist_exclusions = AsyncMock(return_value=None)
    sync._persist_tree_entries = AsyncMock(return_value=(True, 0, len(paths)))
    sync._prune_deleted_paths = AsyncMock(return_value=True)
    c.runtime.ds_call = AsyncMock(return_value=ok_response(_tree(*paths)))
    c.record_sync_point.update_sync_point = AsyncMock()
    sync._policy = PathPolicy(include_specs=getattr(c, "_include", ()), exclude_globs=getattr(c, "_exclude", ()))
    return await sync._full_sync(make_repo(), A), sync


class TestATruncatedListingIsWalkedOnceAndJudgedBeforeThePrune:
    """The subtree walk (a tree too large for one call) lists the tree once, filters or not; a missing Include path stops the prune."""

    @staticmethod
    def _walk(c: MagicMock) -> ReposSync:
        sync = ReposSync(_real_logger(c))
        sync._persist_tree_entries = AsyncMock(return_value=(True, 0, 1))
        sync._prune_deleted_paths = AsyncMock(return_value=True)
        sync._policy = PathPolicy(include_specs=getattr(c, "_include", ()))
        root = SimpleNamespace(truncated=False, tree=[
            SimpleNamespace(path="src", type="tree", sha="t-src", size=None),
            SimpleNamespace(path="lib", type="tree", sha="t-lib", size=None),
        ])
        leaf = {"t-src": ["a.py"], "t-lib": ["b.py"]}

        async def dispatch(_fn: object, _owner: str, _name: str, sha: str, recursive: bool) -> MagicMock:
            if sha == A:
                return ok_response(root)
            return ok_response(SimpleNamespace(truncated=False, tree=[SimpleNamespace(path=p, type="blob", sha="s", size=1) for p in leaf[sha]]))

        c.runtime.ds_call = AsyncMock(side_effect=dispatch)
        c.record_sync_point.update_sync_point = AsyncMock()
        return sync

    async def test_a_missing_include_stops_the_prune_and_names_the_entry(self) -> None:
        c = make_mock_connector()
        c._include = ("src/", "contnet/")
        sync = self._walk(c)
        assert await sync._full_sync_untruncated(make_repo(), A) is False
        sync._prune_deleted_paths.assert_not_awaited()
        assert "contnet/" in _refusals(c)
        written = [call.args[0] for call in c.record_sync_point.update_sync_point.await_args_list]
        assert any("code-refusal" in k for k in written)  # remembered for this commit; the checkpoint is not advanced by the caller

    async def test_the_tree_is_listed_once_when_a_filter_is_set(self) -> None:
        c = make_mock_connector()
        c._include = ("src/", "lib/")
        sync = self._walk(c)
        assert await sync._full_sync_untruncated(make_repo(), A) is True
        assert c.runtime.ds_call.await_count == 3  # the root, then each of its two folders: one call each, not two passes of them
        sync._persist_tree_entries.assert_awaited()
        sync._prune_deleted_paths.assert_awaited_once()

    async def test_the_tree_is_listed_once_when_the_filter_is_an_exclude(self) -> None:
        c = make_mock_connector()
        sync = self._walk(c)
        sync._policy = PathPolicy(exclude_globs=("lib/",))
        assert await sync._full_sync_untruncated(make_repo(), A) is True
        assert c.runtime.ds_call.await_count == 2  # the root and src; lib is not walked at all


class TestATruncatedWalkJudgesTheSameTreeAsAFullListing:
    """Folders the filters drop are not entered by a truncated walk; the prune guard must still see that they hold files."""

    @staticmethod
    def _walk(c: MagicMock, folders: dict[str, list[str]], root_files: tuple[str, ...] = ()) -> ReposSync:
        sync = ReposSync(_real_logger(c))
        sync._persist_tree_entries = AsyncMock(return_value=(True, 0, 1))
        sync._prune_deleted_paths = AsyncMock(return_value=True)
        sync._policy = PathPolicy(include_specs=getattr(c, "_include", ()), exclude_globs=getattr(c, "_exclude", ()))
        root = SimpleNamespace(truncated=False, tree=[
            *(SimpleNamespace(path=d, type="tree", sha=f"t-{d}", size=None) for d in folders),
            *(SimpleNamespace(path=f, type="blob", sha="s", size=1) for f in root_files),
        ])

        async def dispatch(_fn: object, _owner: str, _name: str, sha: str, recursive: bool) -> MagicMock:
            if sha == A:
                return ok_response(root)
            d = sha[2:]
            return ok_response(SimpleNamespace(truncated=False, tree=[SimpleNamespace(path=p, type="blob", sha="s", size=1) for p in folders[d]]))

        c.runtime.ds_call = AsyncMock(side_effect=dispatch)
        c.record_sync_point.update_sync_point = AsyncMock()
        return sync

    async def test_an_exclude_that_covers_every_folder_empties_the_repository_as_it_always_did(self) -> None:
        # src/app.py and docs/guide.md, both directories excluded and no Include entry: the repository holds nothing the admin wants, the prune runs.
        # A refusal here would also block the connector-wide full sync's unlink of the repository's records.
        c = make_mock_connector()
        c._include = ()
        c._exclude = ("src/", "docs/")
        sync = self._walk(c, {"src": ["app.py"], "docs": ["guide.md"]})
        assert await sync._full_sync_untruncated(make_repo(), A) is True
        sync._prune_deleted_paths.assert_awaited_once()
        assert _refusals(c) == ""

    async def test_an_include_that_an_exclude_removes_whole_is_refused_and_nothing_is_pruned(self) -> None:
        c = make_mock_connector()
        c._include = ("src/",)
        c._exclude = ("src/", "docs/")
        sync = self._walk(c, {"src": ["app.py"], "docs": ["guide.md"]})
        assert await sync._full_sync_untruncated(make_repo(), A) is False
        sync._prune_deleted_paths.assert_not_awaited()

    async def test_an_include_that_an_exclude_hides_does_not_refuse_a_sync_whose_other_includes_are_met(self) -> None:
        # Include docs/ and src/, Exclude docs/: a full listing prunes the docs records (kept > 0); the walk used to refuse on every run.
        c = make_mock_connector()
        c._include = ("docs/", "src/")
        c._exclude = ("docs/",)
        sync = self._walk(c, {"src": ["app.py"], "docs": ["guide.md"]})
        assert await sync._full_sync_untruncated(make_repo(), A) is True
        sync._prune_deleted_paths.assert_awaited_once()
        persisted = {path for call in sync._persist_tree_entries.await_args_list for path, *_ in call.args[1]}
        assert "src/app.py" in persisted  # the subtree's own names are prefixed once: never src/src/app.py
        assert not any(p.startswith("src/src") for p in persisted)

    async def test_a_misspelt_include_is_still_refused_next_to_a_hidden_folder(self) -> None:
        c = make_mock_connector()
        c._include = ("src/", "contnet/")
        c._exclude = ("docs/",)
        sync = self._walk(c, {"src": ["app.py"], "docs": ["guide.md"]})
        assert await sync._full_sync_untruncated(make_repo(), A) is False
        sync._prune_deleted_paths.assert_not_awaited()
        assert "contnet/" in _refusals(c)

    async def test_a_folder_the_builtin_rules_drop_is_no_evidence(self) -> None:
        c = make_mock_connector()
        c._exclude = ("node_modules/",)
        sync = self._walk(c, {"node_modules": ["x/index.js"]})
        assert await sync._full_sync_untruncated(make_repo(), A) is True  # built-in rules alone leave nothing: the prune runs
        sync._prune_deleted_paths.assert_awaited_once()


class TestPruneGuards:
    async def test_one_misspelt_include_among_good_ones_refuses_before_anything_is_written(self) -> None:
        c = make_mock_connector()
        c._include = ("src/", "contnet/")
        ok, sync = await _full(c, ("src/a.py", "content/b.py"))
        assert ok is False
        sync._persist_tree_entries.assert_not_awaited()
        sync._prune_deleted_paths.assert_not_awaited()
        assert "contnet/" in _refusals(c)

    async def test_filters_that_leave_nothing_refuse(self) -> None:
        c = make_mock_connector()
        c._exclude = ("src",)
        ok, sync = await _full(c, ("src/a.py", "src/b.py"))
        assert ok is False
        sync._prune_deleted_paths.assert_not_awaited()

    async def test_a_repository_the_builtin_rules_alone_empty_is_pruned_not_refused(self) -> None:
        c = make_mock_connector()
        c._exclude = ("docs/",)  # an unrelated admin filter, active
        ok, sync = await _full(c, ("package-lock.json", "yarn.lock", "node_modules/x/index.js"))
        assert ok is True
        sync._prune_deleted_paths.assert_awaited_once()

    async def test_a_refusal_is_remembered_for_the_same_commit_and_filters(self) -> None:
        c = make_mock_connector()
        c._include = ("nothing/",)
        ok, sync = await _full(c, ("src/a.py",))
        assert ok is False
        written = [call.args for call in c.record_sync_point.update_sync_point.await_args_list]
        assert any("1001-code-refusal" in k and d["sha"] == A for k, d in written)


class TestRefOutsideARun:
    """After a filter save the checkpoints are gone until each repository's next full sync; links, the timestamp backfill
    and streams must still name the pinned commit, never the moving branch."""

    async def test_a_sha_pin_a_run_proved_is_its_own_ref_without_any_call(self) -> None:
        c = _connector(_git(), _filters(pins=[f"acme/widgets@{A}"]))
        c.record_sync_point.read_sync_point = AsyncMock(return_value={"sha": A, "ref": "refs/heads/main", "tip": B})
        sync = ReposSync(c)
        assert await sync.ref_of(make_repo()) == A
        c.data_source.get_branch.assert_not_awaited()

    @pytest.mark.parametrize("proof", [None, {}, {"sha": B}])
    async def test_a_sha_pin_nothing_proved_fails_closed_instead_of_reading_at_an_unproved_commit(self, proof: dict | None) -> None:
        # GitHub serves a fork-only or force-pushed commit by id: the backfill and content reads must not use it without the containment proof.
        c = _connector(_git(), _filters(pins=[f"acme/widgets@{A}"]))
        c.record_sync_point.read_sync_point = AsyncMock(return_value=proof)
        with pytest.raises(PinError):
            await ReposSync(c).ref_of(make_repo())

    async def test_a_tag_whose_name_is_forty_hex_characters_is_read_after_a_restart_with_no_proof(self) -> None:
        # ``resolve`` accepts such a tag (when no commit has that id) and writes no containment proof; the read outside a run must reach the tag lookup.
        git = _git()
        d = "d" * 40  # not a commit of this repository
        git.refs[f"tags/{d}"] = ("commit", A)
        c = _connector(git, _filters(pins=[f"acme/widgets@{d}"]))
        c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        assert await ReposSync(c).ref_of(make_repo()) == A

    async def test_a_forty_hex_name_that_is_a_commit_and_a_tag_is_the_commit_as_in_a_run_so_it_fails_closed_without_proof(self) -> None:
        git = _git()
        git.refs[f"tags/{C}"] = ("commit", A)  # C is a commit of this repository, and a tag of the same name points elsewhere
        c = _connector(git, _filters(pins=[f"acme/widgets@{C}"]))
        c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        with pytest.raises(PinError):
            await ReposSync(c).ref_of(make_repo())  # never the tag's commit A: the run syncs C

    async def test_a_pin_whose_ref_was_edited_is_not_read_on_the_old_refs_proof(self) -> None:
        # ``S~release/a`` proved, then edited to ``S~release/b``: no sync point is deleted by that save, and the new ref has not been shown to contain S.
        c = _connector(_git(), _filters(pins=[f"acme/widgets@{A}~refs/heads/release/b"]))
        c.record_sync_point.read_sync_point = AsyncMock(return_value={"sha": A, "ref": "refs/heads/release/a", "tip": B})
        with pytest.raises(PinError):
            await ReposSync(c).ref_of(make_repo())
        c.record_sync_point.read_sync_point = AsyncMock(return_value={"sha": A, "ref": "refs/heads/release/b", "tip": B})
        assert await ReposSync(c).ref_of(make_repo()) == A

    async def test_a_forty_hex_tag_is_looked_up_once_not_once_per_read(self) -> None:
        git = _git()
        d = "d" * 40
        git.refs[f"tags/{d}"] = ("commit", A)
        c = _connector(git, _filters(pins=[f"acme/widgets@{d}"]))
        c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        sync = ReposSync(c)
        assert await sync.ref_of(make_repo()) == A
        before = len(git.calls)
        assert await sync.ref_of(make_repo()) == A
        assert len(git.calls) == before  # no commit lookup and no tag lookup the second time

    async def test_an_unproven_forty_hex_commit_is_looked_up_once_not_once_per_read(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=[f"acme/widgets@{C}"]))  # C is a commit of this repository, with no proof stored
        c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        sync = ReposSync(c)
        for _ in range(3):
            with pytest.raises(PinError):
                await sync.ref_of(make_repo())
        assert git.count("get_commit") == 1

    async def test_a_cached_tag_answer_is_not_reused_in_the_next_run(self) -> None:
        """``run_sync`` calls ``forget_targets`` once the filters are reloaded: the tag (or the commit) the last run found is looked up again."""
        git = _git()
        d = "d" * 40
        git.refs[f"tags/{d}"] = ("commit", A)
        c = _connector(git, _filters(pins=[f"acme/widgets@{d}"]))
        c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        sync = ReposSync(c)
        assert await sync.ref_of(make_repo()) == A  # cached
        del git.refs[f"tags/{d}"]  # the tag is deleted upstream
        assert await sync.ref_of(make_repo()) == A  # still this run's answer
        sync.forget_targets()  # the next run
        with pytest.raises(PinError):
            await sync.ref_of(make_repo())

    @pytest.mark.parametrize("revision", ["e" * 40, "gone"], ids=["forty-hex", "tag-name"])
    async def test_a_name_that_is_neither_a_commit_nor_a_tag_is_looked_up_once_per_run(self, revision: str) -> None:
        git = _git()
        c = _connector(git, _filters(pins=[f"acme/widgets@{revision}"]))
        c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        sync = ReposSync(c)
        for _ in range(5):
            with pytest.raises(PinError):
                await sync.ref_of(make_repo())
        first = len(git.calls)
        assert first <= 2  # at most the commit lookup and the tag lookup, once
        sync.forget_targets()  # the next run asks again, and finds a tag now
        git.refs[f"tags/{revision}"] = ("commit", A)
        assert await sync.ref_of(make_repo()) == A

    async def test_a_commit_found_once_is_looked_up_again_in_the_next_run(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=[f"acme/widgets@{C}"]))
        c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        sync = ReposSync(c)
        with pytest.raises(PinError):
            await sync.ref_of(make_repo())
        sync.forget_targets()
        with pytest.raises(PinError):
            await sync.ref_of(make_repo())
        assert git.count("get_commit") == 2

    async def test_a_commit_pin_with_a_ref_is_never_answered_by_a_tag_named_like_the_commit(self) -> None:
        git = _git()
        git.refs[f"tags/{C}"] = ("commit", A)  # a tag named C that points at another commit
        c = _connector(git, _filters(pins=[f"acme/widgets@{C}~refs/heads/main"]))
        c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        with pytest.raises(PinError):
            await ReposSync(c).ref_of(make_repo())

    async def test_a_tag_that_no_longer_resolves_is_not_served_from_the_cache_after_the_run_refuses_it(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets@v1"]))
        sync = _sync(c)
        assert await sync.ref_of(make_repo()) == A  # cached
        del git.refs["tags/v1"]
        assert await sync.run(make_repo()) is False
        with pytest.raises(PinError):
            await sync.ref_of(make_repo())

    async def test_a_target_left_by_the_previous_run_does_not_answer_once_the_pin_is_moved(self) -> None:
        git = _git()
        git.commit(B)
        git.refs["tags/v2"] = ("commit", B)
        c = _connector(git, _filters(pins=["acme/widgets@v1"]))
        sync = _sync(c)
        assert await sync.run(make_repo()) is True
        assert await sync.ref_of(make_repo()) == A  # inside the run's memory: the pinned commit
        c.sync_filters = _filters(pins=["acme/widgets@v2"])  # the filters are saved and reloaded for the next run
        sync.forget_targets()
        assert await sync.ref_of(make_repo()) == B  # the saved pin, before the repository has run again

    async def test_moving_a_pin_to_another_ref_at_the_same_tip_rewrites_the_proof_so_it_is_read_after_a_restart(self) -> None:
        git = _git()
        git.refs["heads/release/a"] = ("commit", C)
        git.refs["heads/release/b"] = ("commit", C)  # the same tip as release/a
        c = _connector(git, _filters(pins=[f"acme/widgets@{A}~refs/heads/release/a"]))
        assert await _sync(c).run(make_repo()) is True
        c.sync_filters = _filters(pins=[f"acme/widgets@{A}~refs/heads/release/b"])
        assert await _sync(c).run(make_repo()) is True
        assert c._store[next(k for k in c._store if "pin-check" in k)]["ref"] == "refs/heads/release/b"
        assert await ReposSync(c).ref_of(make_repo()) == A  # a restarted process: no run memory, only the stored proof

    async def test_a_commit_proved_once_and_then_force_pushed_off_its_branch_is_no_longer_read(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=[f"acme/widgets@{A}"]))
        sync = _sync(c)
        assert await sync.run(make_repo()) is True
        assert await sync.ref_of(make_repo()) == A  # proved by that run
        git.commit("d" * 40)  # the branch is force-pushed to a history that does not contain A
        git.refs["heads/main"] = ("commit", "d" * 40)
        assert await _sync(c).run(make_repo()) is False
        with pytest.raises(PinError):
            await ReposSync(c).ref_of(make_repo())  # the backfill and content reads fail closed

    async def test_a_proof_that_cannot_be_deleted_is_overwritten_so_reads_still_fail_closed(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=[f"acme/widgets@{A}"]))
        sync = _sync(c)
        assert await sync.run(make_repo()) is True
        git.commit("d" * 40)
        git.refs["heads/main"] = ("commit", "d" * 40)
        c.record_sync_point.delete_sync_point = AsyncMock(side_effect=RuntimeError("store down"))
        assert await _sync(c).run(make_repo()) is False
        with pytest.raises(PinError):
            await ReposSync(c).ref_of(make_repo())

    async def test_a_proof_that_could_not_be_read_by_the_refusing_run_is_still_cleared(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=[f"acme/widgets@{A}"]))
        assert await _sync(c).run(make_repo()) is True
        git.commit("d" * 40)
        git.refs["heads/main"] = ("commit", "d" * 40)
        real = c.record_sync_point.read_sync_point
        calls = {"n": 0}

        async def flaky(key: str) -> dict | None:
            if "pin-check" in key and calls["n"] == 0:
                calls["n"] += 1
                raise RuntimeError("store hiccup")  # the refusing run cannot read the old proof
            return await real(key)

        c.record_sync_point.read_sync_point = AsyncMock(side_effect=flaky)
        assert await _sync(c).run(make_repo()) is False
        with pytest.raises(PinError):
            await ReposSync(c).ref_of(make_repo())

    async def test_a_tag_pin_is_resolved_once_and_cached(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets@v1"]))
        sync = ReposSync(c)
        assert await sync.ref_of(make_repo()) == A
        assert await sync.ref_of(make_repo()) == A
        assert git.count("get_git_ref") == 1

    async def test_a_missing_tag_fails_closed_instead_of_falling_back_to_the_branch(self) -> None:
        c = _connector(_git(), _filters(pins=["acme/widgets@gone"]))
        with pytest.raises(PinError):
            await ReposSync(c).ref_of(make_repo())

    async def test_two_repositories_with_different_pins_each_get_their_own_ref(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets#1@v1", "acme/gadgets#2@v2"]))
        sync = ReposSync(c)
        assert await sync.ref_of(make_repo(repo_id=1, name="widgets")) == A
        assert await sync.ref_of(make_repo(repo_id=2, name="gadgets")) == B
        assert await sync.ref_of(make_repo(repo_id=3, name="plain")) == "main"

    async def test_in_a_run_the_target_of_that_repository_is_used(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets#1001@v1"]))
        sync = _sync(c)
        await sync.run(make_repo(repo_id=1001))
        assert sync.ref_in_run(make_repo(repo_id=1001)) == A
        assert sync.ref_in_run(make_repo(repo_id=5)) == "main"

    async def test_a_stream_uses_the_records_own_commit_and_the_404_retry_does_too(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets@v1"]))  # the pin resolves to A; the record below was synced at B
        sync = ReposSync(c)
        sync._fetch_blob_by_sha = AsyncMock(return_value=None)
        repo, renamed = make_repo(repo_id=1001), make_repo(repo_id=1001, name="renamed")
        answers = iter([ok_response(repo), ok_response(renamed)])  # the second lookup finds the repository under its new name
        c.runtime.get_repo_by_id = AsyncMock(side_effect=lambda _id: next(answers))
        c.runtime.forget_repo_lookup = AsyncMock()
        calls: list[tuple[str, str, str | None]] = []

        async def contents(owner: str, name: str, path: str, ref: str | None = None) -> MagicMock:
            calls.append((name, path, ref))
            res = MagicMock()
            res.success, res.data, res.status_code, res.error = False, None, 404, "Not Found"
            return res

        c.data_source.get_file_contents = contents
        c.runtime.ds_call = lambda method, *a, **k: method(*a, **k)
        record = SimpleNamespace(
            id="r1", external_record_group_id="1001-code-repository", file_path="src/a.py", file_hash=None, size_in_bytes=None, commit_sha=B,
        )
        with pytest.raises(Exception):  # noqa: B017 - the final 404 is the point; the requests made are what is asserted
            await sync.fetch_code_file_content(record)
        # Both reads ask for the record's commit B, never the pin's commit A and never the branch; the second goes to the new name.
        assert calls == [("widgets", "src/a.py", B), ("renamed", "src/a.py", B)]
        c.runtime.forget_repo_lookup.assert_awaited_once_with(1001)


class TestAnUnreadableStoredEntry:
    async def test_the_repository_it_names_is_not_synced_and_nothing_is_read(self) -> None:
        """`acme/widgets#1001:a:b` cannot be applied; the run fails with the reason, never "include everything"."""
        c = _connector(_git(), _filters(includes=["acme/widgets#1001:a:b"]))
        sync = _sync(c)

        assert await sync.run(make_repo(repo_id=1001)) is False

        c.data_source.get_branch.assert_not_awaited()
        sync._full_sync.assert_not_awaited()
        assert logged_line(c._log_records.records, logging.WARNING, "`:`")  # one skipped repository
        assert _refusals(c) == ""
        assert await sync.run(make_repo(repo_id=2002, name="other")) is True  # another repository is untouched


class TestTheContentRetryIsGuardedLikeTheFirstRead:
    async def test_a_pin_that_goes_missing_during_the_404_retry_is_a_503_not_an_unhandled_error(self) -> None:
        """a legacy record (no commit) of a renamed, pinned repository whose tag is gone when the retry asks."""
        from fastapi import HTTPException

        c = _connector(_git(), _filters(pins=["acme/widgets@v1"]))
        sync = ReposSync(c)
        sync._fetch_blob_by_sha = AsyncMock(return_value=None)
        old, renamed = make_repo(repo_id=1001), make_repo(repo_id=1001, name="renamed")
        answers = iter([ok_response(old), ok_response(renamed)])
        c.runtime.get_repo_by_id = AsyncMock(side_effect=lambda _id: next(answers))
        c.runtime.forget_repo_lookup = AsyncMock()
        asked = iter([A, PinError("no tag 'v1'")])

        async def ref_of(_repo: object) -> str:
            value = next(asked)
            if isinstance(value, Exception):
                raise value
            return value

        sync.ref_of = ref_of
        not_found = MagicMock()
        not_found.success, not_found.data, not_found.status_code, not_found.error = False, None, 404, "Not Found"
        c.runtime.ds_call = AsyncMock(return_value=not_found)
        record = SimpleNamespace(id="r1", external_record_group_id="1001-code-repository", file_path="a.py", file_hash=None, size_in_bytes=None, commit_sha=None)

        with pytest.raises(HTTPException) as raised:
            await sync.fetch_code_file_content(record)

        assert raised.value.status_code == 503


class TestThePersonalConnectorRunsPinsAndIncludesToo:
    """The personal GitHub connector shares ``ReposSync`` with the team connector, so its own instance must pin and include the same way."""

    @staticmethod
    def _personal(git: FakeGitRepo, filters: FilterCollection) -> GithubConnector:
        connector = GithubConnector(MagicMock(), MagicMock(), MagicMock(), MagicMock(), "c-1", "personal", "u-1")
        shared = _connector(git, filters)           # its data source, sync point and wiring, as the team tests build them
        for name in ("data_source", "runtime", "record_sync_point", "sync_filters"):
            setattr(connector, name, getattr(shared, name))
        connector.repos._full_sync = AsyncMock(return_value=True)
        connector.repos._incremental_sync = AsyncMock(return_value=True)
        connector.repos._load_linguist_exclusions = AsyncMock(return_value=None)
        connector.repos._record_synced_commit = AsyncMock()
        connector._store = shared._store
        return connector

    async def test_a_pin_syncs_the_pinned_commit_and_never_reads_the_branch(self) -> None:
        c = self._personal(_git(), _filters(pins=["acme/widgets@v1"]))

        assert await c.repos.run(make_repo()) is True

        assert c.repos._full_sync.await_args.args[1] == A
        c.data_source.get_branch.assert_not_awaited()
        assert next(v for k, v in c._store.items() if "1001-code-repository" in k)["default_branch"] == "pin:v1"

    async def test_include_paths_narrow_the_listing_policy(self) -> None:
        c = self._personal(_git(), _filters(pins=["acme/widgets@v1"], includes=["acme/widgets:chrome/"]))

        assert await c.repos.run(make_repo()) is True

        assert c.repos._policy.include_specs == ("chrome/",)


@pytest.mark.parametrize("module, cls", [
    ("app.connectors.sources.github_teams.connector", "GitHubTeamsConnector"),
    ("app.connectors.sources.github.connector", "GithubConnector"),
])
def test_both_github_connectors_declare_the_pin_and_path_filters(module: str, cls: str) -> None:
    """The pin and path entries are saved through the connector's declared filter fields: a connector that does not declare one has no way to
    set it, so the personal connector's builder must list the same three as the team connector's."""
    import importlib

    connector = getattr(importlib.import_module(module), cls)
    declared = {f["name"] for f in connector._connector_metadata["config"]["filters"]["sync"]["schema"]["fields"]}

    assert {SyncFilterKey.PINNED_REVISIONS.value, SyncFilterKey.INCLUDE_PATHS.value, SyncFilterKey.EXCLUDE_PATHS.value} <= declared


class TestAStoredPinThatCannotBeReadIsNotTheBranch:
    async def test_a_read_outside_a_run_fails_closed_instead_of_answering_with_the_branch(self) -> None:
        c = _connector(_git(), _filters(pins=["acme/widgets#1001@v1~"]))  # a run refuses this entry (an empty ref)
        sync = _sync(c)
        assert await sync.run(make_repo(repo_id=1001)) is False
        with pytest.raises(PinError, match="cannot be read"):
            await sync.ref_of(make_repo(repo_id=1001))  # the timestamp backfill and content reads would otherwise date records from the branch

    async def test_a_repository_with_no_pin_keeps_the_branch_whatever_a_neighbour_stores(self) -> None:
        c = _connector(_git(), _filters(pins=["acme/other#2002@v1~"]))
        assert await ReposSync(c).ref_of(make_repo(repo_id=1001)) == "main"

    async def test_a_malformed_include_entry_does_not_stop_reads_of_the_repository(self) -> None:
        c = _connector(_git(), _filters(includes=["acme/widgets#1001:a:b"]))
        assert await ReposSync(c).ref_of(make_repo(repo_id=1001)) == "main"


class TestAStaleTagLookupCannotRepopulateTheCache:
    async def test_a_lookup_in_flight_when_the_pin_is_refused_does_not_store_its_answer(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=["acme/widgets@v1"]))
        sync = ReposSync(_real_logger(c))
        repo = make_repo()
        entry = code_pin_for(c.sync_filters, repo.id, repo.full_name)
        calls = {"n": 0}

        async def lookup(_owner: str, _name: str, _tag: str) -> str | None:
            calls["n"] += 1
            if calls["n"] == 1:
                await sync._pinned_target(repo, entry)  # the run refuses the pin (the tag is gone) while this read is in flight
                return A  # the answer of the read that began before the refusal
            return None

        sync.pins.tag_commit = lookup  # type: ignore[method-assign]
        assert await sync.ref_of(repo) == A  # that read still gets its own answer
        assert not sync._tag_commits  # but it is not remembered
        with pytest.raises(PinError):
            await sync.ref_of(repo)  # the next read asks again and finds the tag gone


class TestARefusedProofIsNotHonouredWhenItCannotBeCleared:
    async def test_a_proof_that_neither_deletes_nor_overwrites_is_not_read_by_the_same_process(self) -> None:
        git = _git()
        c = _connector(git, _filters(pins=[f"acme/widgets@{A}"]))
        sync = _sync(c)
        assert await sync.run(make_repo()) is True
        assert await sync.ref_of(make_repo()) == A  # proved
        git.commit("d" * 40)
        git.refs["heads/main"] = ("commit", "d" * 40)  # force-pushed off the branch
        c.record_sync_point.delete_sync_point = AsyncMock(side_effect=RuntimeError("store down"))
        real_update = c.record_sync_point.update_sync_point.side_effect

        async def update(key: str, data: dict) -> None:
            if "pin-check" in key:
                raise RuntimeError("store down")
            await real_update(key, data)

        c.record_sync_point.update_sync_point = AsyncMock(side_effect=update)
        assert await sync.run(make_repo()) is False
        assert c._store[next(k for k in c._store if "pin-check" in k)]["sha"] == A  # the old proof is still stored
        with pytest.raises(PinError):
            await sync.ref_of(make_repo())


class TestAMoveUnderFiltersMarksTheCheckpointBeforeTheListingWrites:
    @pytest.mark.parametrize("filters", [{"includes": ["acme/widgets:src/"]}, {"excludes": ["docs/"]}], ids=["include", "exclude"])
    async def test_a_listing_that_fails_part_way_leaves_the_marker_so_restoring_the_old_pin_lists_again(self, filters: dict) -> None:
        git = _git()
        base = {"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1", "exclude_meaning": EXCLUDE_MEANING_VERSION}
        c = _connector(git, _filters(pins=["acme/widgets@v2"], **filters), checkpoint=base)
        s1 = _sync(c)
        s1._full_sync = AsyncMock(return_value=False)  # wrote some records, then a request failed
        assert await s1.run(make_repo()) is False
        cp = _checkpoint(c)
        assert (cp["applying"], cp["last_commit_sha"]) == (B, A)
        c.sync_filters = _filters(pins=["acme/widgets@v1"], **filters)  # the admin restores the old pin: same commit as the checkpoint
        s2 = _sync(c)
        assert await s2.run(make_repo()) is True
        s2._full_sync.assert_awaited_once()  # not "unchanged; skipping"
        assert _checkpoint(c)["applying"] is None

    async def test_a_listing_that_succeeds_clears_the_marker(self) -> None:
        git = _git()
        base = {"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1", "exclude_meaning": EXCLUDE_MEANING_VERSION, "included": ["src/"]}
        c = _connector(git, _filters(pins=["acme/widgets@v2"], includes=["acme/widgets:src/"]), checkpoint=base)
        sync = _sync(c)
        assert await sync.run(make_repo()) is True
        assert _checkpoint(c)["applying"] is None and _checkpoint(c)["last_commit_sha"] == B

    async def test_a_first_sync_has_no_checkpoint_to_mark(self) -> None:
        c = _connector(_git(), _filters(includes=["acme/widgets:src/"]))
        sync = _sync(c)
        assert await sync.run(make_repo()) is True
        assert "applying" not in _checkpoint(c) or _checkpoint(c)["applying"] is None


class TestAFailedGitattributesReadIsNotRemembered:
    @staticmethod
    async def _refuse_once(c: MagicMock, *, readable: bool) -> ReposSync:
        sync = ReposSync(_real_logger(c))
        if readable:
            c.data_source.get_file_contents = AsyncMock(return_value=failed_response(status_code=404))
        else:
            c.data_source.get_file_contents = AsyncMock(return_value=failed_response(status_code=502))

        async def call(fn: object, *a: object, **k: object) -> object:
            return await fn(*a, **k)  # type: ignore[operator]

        c.runtime.ds_call = AsyncMock(side_effect=call)
        sync._linguist_complete = True
        await sync._load_linguist_exclusions(make_repo(), A)
        await sync._refuse(make_repo(), A, "Include path 'x/' selects no file")
        return sync

    async def test_an_unreadable_file_leaves_no_refusal_for_the_next_run(self) -> None:
        c = make_mock_connector()
        c.record_sync_point.update_sync_point = AsyncMock()
        await self._refuse_once(c, readable=False)
        c.record_sync_point.update_sync_point.assert_not_awaited()
        assert "selects no file" in _refusals(c)  # still reported

    async def test_an_absent_file_is_no_rules_and_the_refusal_is_remembered(self) -> None:
        c = make_mock_connector()
        c.record_sync_point.update_sync_point = AsyncMock()
        await self._refuse_once(c, readable=True)
        written = [call.args[0] for call in c.record_sync_point.update_sync_point.await_args_list]
        assert any("code-refusal" in k for k in written)

    async def test_a_raising_read_is_incomplete_too(self) -> None:
        c = make_mock_connector()
        c.record_sync_point.update_sync_point = AsyncMock()
        sync = ReposSync(_real_logger(c))
        c.runtime.ds_call = AsyncMock(side_effect=RuntimeError("network"))
        await sync._load_linguist_exclusions(make_repo(), A)
        await sync._refuse(make_repo(), A, "why")
        c.record_sync_point.update_sync_point.assert_not_awaited()

    async def test_a_run_judges_each_repository_on_its_own_read(self) -> None:
        c = _connector(_git(), _filters(includes=["acme/widgets:src/"]), checkpoint=None)
        sync = ReposSync(_real_logger(c))
        sync._linguist_complete = False  # left over from the previous repository
        sync._full_sync = AsyncMock(return_value=True)
        sync._record_synced_commit = AsyncMock()
        sync._load_linguist_exclusions = AsyncMock(return_value=None)
        await sync.run(make_repo())
        assert sync._linguist_complete is True


class TestAnUnstorableNameIsNotAnIncludeMatch:
    TREE = ("src/bad\ufffd.py", "lib/b.py")

    async def test_a_listing_whose_only_include_match_cannot_be_stored_refuses_and_prunes_nothing(self) -> None:
        c = make_mock_connector()
        c._include = ("src/",)
        ok, sync = await _full(c, self.TREE)
        assert ok is False
        sync._prune_deleted_paths.assert_not_awaited()
        assert "src/" in _refusals(c)

    async def test_the_truncated_walk_judges_it_the_same_way(self) -> None:
        c = make_mock_connector()
        c._include = ("src/",)
        sync = TestATruncatedWalkJudgesTheSameTreeAsAFullListing._walk(c, {"src": ["bad\ufffd.py"], "lib": ["b.py"]})
        assert await sync._full_sync_untruncated(make_repo(), A) is False
        sync._prune_deleted_paths.assert_not_awaited()

    async def test_a_storable_match_still_passes(self) -> None:
        c = make_mock_connector()
        c._include = ("src/",)
        ok, sync = await _full(c, ("src/bad\ufffd.py", "src/good.py", "lib/b.py"))
        assert ok is True
        sync._prune_deleted_paths.assert_awaited_once()


class TestARefIsNotAnsweredByATagCache:
    async def test_a_pin_that_gains_a_ref_does_not_reuse_the_tag_answer_of_the_ref_less_pin(self) -> None:
        git = _git()
        git.refs[f"tags/{C}"] = ("commit", A)  # a tag named like the commit C
        c = _connector(git, _filters(pins=[f"acme/widgets@{C}"]))
        c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        sync = ReposSync(_real_logger(c))
        sync._commit_ids.add((1001, C))  # irrelevant to the tag cache; keeps the ref-less lookup to the tag path
        sync._tag_commits[(1001, C)] = A  # the ref-less pin was answered by the tag
        c.sync_filters = _filters(pins=[f"acme/widgets@{C}~refs/heads/main"])
        with pytest.raises(PinError):
            await sync.ref_of(make_repo())  # a qualified pin needs the containment proof, which nothing gave


class TestARefusalIsHeldOnlyToAFullListing:
    async def test_a_refusal_remembered_under_other_builtin_rules_is_not_held_against_the_commit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        c = _connector(_git(), _filters(includes=["acme/widgets:src/"]))
        sync = _sync(c)
        before = sync._filters_hash()
        from app.connectors.sources.github_teams import repos as repos_module

        monkeypatch.setattr("app.connectors.sources.github_teams.repos.BUILTIN_RULES_VERSION", repos_module.BUILTIN_RULES_VERSION + 1)
        assert sync._filters_hash() != before  # the same commit under the same filters is listed again once the built-in rules changed
        monkeypatch.undo()
        monkeypatch.setattr("app.connectors.sources.github_teams.repos.EXCLUDE_MEANING_VERSION", 99)
        assert sync._filters_hash() != before  # and once an Exclude entry means something else

    async def test_a_difference_sync_of_a_commit_refused_as_a_listing_still_runs(self) -> None:
        git = _git()
        base = {"builtin_rules": _RULES, "last_commit_sha": B, "default_branch": "main", "exclude_meaning": EXCLUDE_MEANING_VERSION, "included": ["src/"]}
        c = _connector(git, _filters(includes=["acme/widgets:src/"]), checkpoint=base)
        sync = _sync(c)
        await sync._refuse(make_repo(), C, "Include path 'src/' selects no file")  # an earlier guarded listing of C was refused (policy as in the run)
        sync._filters_hash = lambda: "same"  # type: ignore[method-assign]
        c._store[next(k for k in c._store if "code-refusal" in k)]["filters"] = "same"
        assert await sync.run(make_repo()) is True  # main moved B -> C: the delta applies, the cached listing refusal does not stop it
        sync._incremental_sync.assert_awaited_once()

    async def test_a_guarded_listing_of_that_commit_is_still_refused_from_the_cache(self) -> None:
        git = _git()
        base = {"builtin_rules": _RULES, "last_commit_sha": A, "default_branch": "pin:v1", "exclude_meaning": EXCLUDE_MEANING_VERSION, "included": ["src/"]}
        c = _connector(git, _filters(pins=["acme/widgets@v2"], includes=["acme/widgets:src/"]), checkpoint=base)
        sync = _sync(c)
        sync._filters_hash = lambda: "same"  # type: ignore[method-assign]
        c._store[sync._sync_point_key(1001, "code-refusal")] = {"sha": B, "filters": "same", "why": "no"}
        c.record_sync_point.read_sync_point = AsyncMock(side_effect=lambda k: c._store.get(k) or (dict(base) if "code-repository" in k else None))
        assert await sync.run(make_repo()) is False
        sync._full_sync.assert_not_awaited()


class TestAnIncludeChangeIsActedOnByTheRepositoryItChanged:
    """Saving an Include entry owes no full sync of the connector: each repository compares the entries its checkpoint remembers with the saved ones."""

    @staticmethod
    def _checkpoint(repo_id: int, included: list[str] | None) -> dict:
        return {"builtin_rules": _RULES, "last_commit_sha": C, "default_branch": "main", "exclude_meaning": EXCLUDE_MEANING_VERSION, "included": included}

    async def _two_repositories(self, filters: FilterCollection | None, stored: dict[int, list[str] | None]) -> tuple[MagicMock, ReposSync]:
        c = _connector(_git(), filters)
        c.record_sync_point.read_sync_point = AsyncMock(
            side_effect=lambda key: next((self._checkpoint(i, inc) for i, inc in stored.items() if f"{i}-code-repository" in key), None)
            if "-code-repository" in key else None)
        c.record_sync_point.update_sync_point = AsyncMock()
        c.data_source.get_branch = AsyncMock(return_value=ok_response(SimpleNamespace(commit=SimpleNamespace(sha=C))))
        return c, _sync(c)

    async def test_editing_one_repositorys_include_lists_only_that_repository(self) -> None:
        filters = _filters(includes=["acme/widgets:src/", "acme/other#1002:docs/"])
        c, sync = await self._two_repositories(filters, {1001: ["src/", "lib/"], 1002: ["docs/"]})
        assert await sync.run(make_repo(repo_id=1001)) is True      # its entries were src/ and lib/, now src/
        assert sync._full_sync.await_count == 1
        assert await sync.run(make_repo(repo_id=1002, name="other")) is True      # unchanged: nothing to list
        assert sync._full_sync.await_count == 1
        assert sync._incremental_sync.await_count == 0      # and nothing is difference-synced either: the commit has not moved

    async def test_a_removed_entry_returns_the_repository_to_its_whole_file_set(self) -> None:
        c, sync = await self._two_repositories(_filters(pins=["acme/widgets@v1"]), {1001: ["src/"]})
        assert await sync.run(make_repo(repo_id=1001)) is True
        sync._full_sync.assert_awaited_once()      # listed again with no entry: the files it had left out are added
        written = [call.args[1] for call in c.record_sync_point.update_sync_point.await_args_list]
        assert any("included" in w and w["included"] is None for w in written)      # and the checkpoint no longer names entries

    async def test_the_include_change_is_logged_once_by_repository_id_and_counts_only(self) -> None:
        c, sync = await self._two_repositories(_filters(includes=["acme/widgets:src/"]), {1001: ["docs/", "lib/"]})
        assert await sync.run(make_repo(repo_id=1001)) is True
        records = c._log_records.records
        line = logged_line(records, logging.INFO, "Include paths of repository 1001 changed")
        assert line.getMessage() == "Include paths of repository 1001 changed (2 entries -> 1); checking them on a full listing"
        assert_not_logged(records, "No code checkpoint")      # that line says there is none; this one has a checkpoint

    async def test_a_repository_listed_under_the_saved_entries_is_not_listed_again(self) -> None:
        c, sync = await self._two_repositories(_filters(includes=["acme/widgets:src/"]), {1001: ["src/"]})
        assert await sync.run(make_repo(repo_id=1001)) is True
        sync._full_sync.assert_not_awaited()

    async def test_a_run_cut_short_leaves_the_change_to_the_next_run(self) -> None:
        """A crash (or a failed listing) between saving the filters and finishing the listing: the checkpoint still names the old entries."""
        c, sync = await self._two_repositories(_filters(includes=["acme/widgets:src/"]), {1001: ["docs/"]})
        sync._full_sync = AsyncMock(side_effect=[False, True])
        assert await sync.run(make_repo(repo_id=1001)) is False
        written = [call.args[1] for call in c.record_sync_point.update_sync_point.await_args_list]
        assert not any(w.get("included") for w in written)      # the new entries were not remembered
        assert await sync.run(make_repo(repo_id=1001)) is True      # the next run lists again and now finishes
        assert sync._full_sync.await_count == 2
        assert any(w.get("included") == ["src/"] for w in [call.args[1] for call in c.record_sync_point.update_sync_point.await_args_list])


class TestAFailedDifferenceFallsBackToTheRefusalCache:
    async def test_a_commit_refused_as_a_listing_is_not_listed_again_after_a_failed_difference_sync(self) -> None:
        git = _git()
        base = {"builtin_rules": _RULES, "last_commit_sha": B, "default_branch": "main", "exclude_meaning": EXCLUDE_MEANING_VERSION, "included": ["src/"]}
        c = _connector(git, _filters(includes=["acme/widgets:src/"]), checkpoint=base)
        sync = _sync(c)
        sync._incremental_sync = AsyncMock(return_value=False)  # the difference B -> C cannot be applied: the run falls back to a listing
        sync._filters_hash = lambda: "same"  # type: ignore[method-assign]  # the policy is loaded by the run
        c._store[sync._sync_point_key(1001, "code-refusal")] = {"sha": C, "filters": "same", "why": "no"}  # an earlier listing of C was refused
        c.record_sync_point.read_sync_point = AsyncMock(side_effect=lambda k: c._store.get(k) or (dict(base) if "code-repository" in k else None))
        assert await sync.run(make_repo()) is False
        sync._incremental_sync.assert_awaited_once()
        sync._full_sync.assert_not_awaited()  # that listing under these filters was refused: no listing is paid for


class TestAFailedCheckpointReadWritesNothing:
    async def test_a_checkpoint_that_cannot_be_read_stops_the_run_before_any_listing(self) -> None:
        c = _connector(_git(), _filters(pins=["acme/widgets@v2"], includes=["acme/widgets:src/"]))
        c.record_sync_point.read_sync_point = AsyncMock(side_effect=RuntimeError("store hiccup"))
        sync = _sync(c)
        assert await sync.run(make_repo()) is False
        sync._full_sync.assert_not_awaited()
        sync._incremental_sync.assert_not_awaited()
        c.record_sync_point.update_sync_point.assert_not_awaited()


class TestAnUnreadableGitattributesStopsTheRun:
    async def test_the_run_lists_and_prunes_nothing_and_a_missing_file_does_not_stop_it(self) -> None:
        c = _connector(_git(), _filters(includes=["acme/widgets:src/"]))
        sync = ReposSync(_real_logger(c))
        sync._full_sync = AsyncMock(return_value=True)
        sync._record_synced_commit = AsyncMock()

        async def unreadable(*_a: object) -> None:
            sync._linguist_complete = False

        sync._load_linguist_exclusions = AsyncMock(side_effect=unreadable)
        assert await sync.run(make_repo()) is False
        sync._full_sync.assert_not_awaited()
        sync._load_linguist_exclusions = AsyncMock(return_value=None)
        assert await sync.run(make_repo()) is True
