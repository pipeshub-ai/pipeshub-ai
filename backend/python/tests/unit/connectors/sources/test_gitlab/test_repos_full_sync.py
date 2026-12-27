"""Unit tests for gitlab ReposSync full sync, checkpoints, and blob processing.

Covers:
- _sync_repo_full: empty repo, GraphQL errors, pagination
- build_code_file_records: field mapping, dotfile skipping, indexing flag
- _get_code_repo_checkpoint / _update_code_repo_checkpoint: happy path, missing, exception
- _fetch_code_file_content: streaming delegation
- cancel_timestamp_backfill / schedule_timestamp_backfill
"""
from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.parsers.code_parser.path_policy import EXCLUDE_MEANING_VERSION
from app.connectors.sources.gitlab import repos as repos_module
from app.connectors.sources.gitlab.repos import ReposSync, WalkOutcome

from .conftest import make_mock_connector, paged_res, failed_res

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture(autouse=True)
def _no_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero the tree-page retry backoff so abort-path tests stay fast."""
    monkeypatch.setattr(repos_module, "_GITLAB_TREE_PAGE_RETRY_BACKOFF_SECONDS", 0)

pytestmark = pytest.mark.anyio

_PROJECT_ID = 10
_PROJECT_PATH = "ns/project"


def _graphql_tree_response(nodes: list[dict], has_next: bool = False, cursor: str = "") -> MagicMock:
    """Build a GraphQL tree page mock response."""
    res = MagicMock()
    res.success = True
    res.error = None
    data = {
        "data": {
            "project": {
                "repository": {
                    "paginatedTree": {
                        "nodes": [{"trees": {"nodes": nodes}}],
                        "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                    }
                }
            }
        }
    }
    res.data = json.dumps(data)
    return res


def _graphql_blob_response(nodes: list[dict], has_next: bool = False, cursor: str = "") -> MagicMock:
    """Build a GraphQL blob page mock response."""
    res = MagicMock()
    res.success = True
    res.error = None
    data = {
        "data": {
            "project": {
                "repository": {
                    "paginatedTree": {
                        "nodes": [{"blobs": {"nodes": nodes}}],
                        "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                    }
                }
            }
        }
    }
    res.data = json.dumps(data)
    return res


def _error_graphql_res() -> MagicMock:
    res = MagicMock()
    res.success = False
    res.data = None
    res.error = "graphql error"
    return res


# ===========================================================================
# Checkpoint tests
# ===========================================================================


class TestKeepStoredCode:
    @staticmethod
    def _repos(tx: MagicMock) -> tuple[MagicMock, ReposSync]:
        c = make_mock_connector()

        @asynccontextmanager
        async def transaction() -> AsyncIterator[MagicMock]:
            yield tx

        c.data_store_provider = MagicMock(transaction=transaction)
        return c, ReposSync(c)

    async def test_notes_only_this_projects_code(self) -> None:
        tx = MagicMock(get_nodes_by_filters=AsyncMock(return_value=[{"_key": "r1"}, {"_key": "r2"}]))
        c, repos = self._repos(tx)

        await repos._keep_stored_code(_PROJECT_ID, _PROJECT_PATH)

        kwargs = tx.get_nodes_by_filters.await_args.kwargs
        assert kwargs["filters"] == {"connectorId": c.connector_id, "externalGroupId": f"{_PROJECT_ID}-code-repository"}
        assert kwargs["raise_on_error"] is True
        c.data_entities_processor.note_kept_records.assert_called_once_with(c.connector_id, ["r1", "r2"], access_read=True)
        c.note_sync_problem.assert_not_called()

    async def test_failed_lookup_is_a_sync_problem(self) -> None:
        tx = MagicMock(get_nodes_by_filters=AsyncMock(side_effect=RuntimeError("graph down")))
        c, repos = self._repos(tx)

        await repos._keep_stored_code(_PROJECT_ID, _PROJECT_PATH)

        [problem] = [call.args[0] for call in c.note_sync_problem.call_args_list]
        assert _PROJECT_PATH in problem
        c.data_entities_processor.note_kept_records.assert_not_called()


class TestCodeRepoCheckpoints:
    async def test_read_checkpoint_returns_sha_when_present(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)

        c.record_sync_point.read_sync_point = AsyncMock(
            return_value={"last_commit_sha": "abc123"}
        )

        sha, path, branch = await repos._get_code_repo_checkpoint(_PROJECT_ID)

        assert sha == "abc123"
        assert path is None  # written before the project path was kept
        assert branch is None  # written before branch selection

    async def test_read_checkpoint_returns_none_when_missing(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)

        c.record_sync_point.read_sync_point = AsyncMock(return_value=None)

        sha, _, _ = await repos._get_code_repo_checkpoint(_PROJECT_ID)

        assert sha is None

    async def test_read_checkpoint_returns_none_on_exception(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)

        c.record_sync_point.read_sync_point = AsyncMock(side_effect=Exception("DB error"))

        sha, _, _ = await repos._get_code_repo_checkpoint(_PROJECT_ID)

        assert sha is None

    async def test_update_checkpoint_calls_update_sync_point(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)

        await repos._update_code_repo_checkpoint(_PROJECT_ID, "new-sha", "acme/project", "release/2.x")

        c.record_sync_point.update_sync_point.assert_called_once()
        _key, data = c.record_sync_point.update_sync_point.call_args.args
        assert data.pop("nonce")  # a fresh one on every write: the scheme stamp is checked against it
        assert data == {
            "last_commit_sha": "new-sha", "project_path": "acme/project", "branch": "release/2.x", "exclude_meaning": EXCLUDE_MEANING_VERSION,
            "included": [], "applying": False,
        }

    async def test_older_builds_rename_walk_at_the_same_sha_invalidates_the_stamp(self) -> None:
        """An older build rewalks a renamed project at the same sha (storing encoded ids) and merges the new path into the
        checkpoint, keeping this build's nonce. The stamp must no longer let git apply a raw-id delta to those records."""
        from app.connectors.sources.gitlab.code_scheme import read_code_scheme
        from app.connectors.sources.gitlab.git_sync import stamp_valid

        c = make_mock_connector()
        repos = ReposSync(c)
        store: dict[str, dict] = {}

        async def merge(key: str, data: dict) -> None:  # the stores merge (``SET sp += $data``)
            store.setdefault(key, {}).update(data)

        c.record_sync_point.update_sync_point = AsyncMock(side_effect=merge)
        c.record_sync_point.read_sync_point = AsyncMock(side_effect=lambda key: dict(store.get(key, {})))

        await repos._update_code_repo_checkpoint(_PROJECT_ID, "sha-a", "g/p", "main", stamp=True)
        checkpoint = await repos._get_code_sync_point(_PROJECT_ID)
        assert stamp_valid(checkpoint, await read_code_scheme(c.record_sync_point, _PROJECT_ID))

        await merge(repos_module._code_sync_point_key(_PROJECT_ID), {"last_commit_sha": "sha-a", "project_path": "g/renamed"})
        checkpoint = await repos._get_code_sync_point(_PROJECT_ID)
        assert not stamp_valid(checkpoint, await read_code_scheme(c.record_sync_point, _PROJECT_ID))


# ===========================================================================
# _sync_repo_full tests
# ===========================================================================


class TestSyncRepoFull:
    async def test_empty_repo_returns_true(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)

        empty_res = MagicMock()
        empty_res.success = True
        empty_res.error = None
        data = {"data": {"project": {"repository": {"paginatedTree": {}}}}}
        empty_res.data = json.dumps(data)

        c.runtime.ds_call_async = AsyncMock(return_value=empty_res)
        # The root listing agrees the tree is empty.
        c.runtime.ds_call = AsyncMock(return_value=MagicMock(success=True, data=[]))
        repos.build_code_file_records = AsyncMock()

        result = await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH)
        assert result is WalkOutcome.COMPLETE

    async def test_graphql_tree_error_returns_false(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)

        c.runtime.ds_call_async = AsyncMock(side_effect=Exception("network error"))

        result = await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH)
        assert result is WalkOutcome.FAILED

    async def test_no_tree_data_returns_false(self) -> None:
        """An empty response body is a failed request, not an empty repo: the
        checkpoint must not advance past it."""
        c = make_mock_connector()
        repos = ReposSync(c)

        res = MagicMock()
        res.success = True
        res.data = None
        c.runtime.ds_call_async = AsyncMock(return_value=res)

        result = await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH)
        assert result is WalkOutcome.FAILED

    async def test_graphql_errors_key_returns_false(self) -> None:
        """A page carrying a top-level errors key aborts the walk."""
        c = make_mock_connector()
        repos = ReposSync(c)

        err_res = MagicMock()
        err_res.success = True
        err_res.data = json.dumps({"errors": [{"message": "forbidden"}]})
        c.runtime.ds_call_async = AsyncMock(return_value=err_res)
        repos.build_code_file_records = AsyncMock()

        result = await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH)
        assert result is WalkOutcome.FAILED

    async def test_folders_and_files_come_from_one_walk(self) -> None:
        """One page carries both node types, so a single-page repo costs exactly
        one request instead of the two full walks this replaced."""
        c = make_mock_connector()
        repos = ReposSync(c)

        page = {
            "data": {"project": {"repository": {"paginatedTree": {
                "nodes": [{
                    "trees": {"nodes": [{
                        "name": "src", "path": "src", "sha": "t1", "type": "tree",
                        "webPath": "/ns/project/-/tree/HEAD/src", "webUrl": "https://gitlab.com/x",
                    }]},
                    "blobs": {"nodes": [{
                        "name": "a.py", "path": "src/a.py", "sha": "b1", "type": "blob",
                        "webPath": "/ns/project/-/blob/HEAD/src/a.py", "webUrl": "https://gitlab.com/y",
                    }]},
                }],
                "pageInfo": {"hasNextPage": False, "endCursor": ""},
            }}}}
        }
        res = MagicMock(success=True, error=None, data=json.dumps(page))
        c.runtime.ds_call_async = AsyncMock(return_value=res)
        repos._process_records = AsyncMock()
        repos.build_code_file_records = AsyncMock()

        result = await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH)

        assert result is WalkOutcome.COMPLETE
        assert c.runtime.ds_call_async.await_count == 1
        repos._process_records.assert_awaited_once()
        repos.build_code_file_records.assert_awaited_once()
        assert repos.build_code_file_records.await_args.args[0][0]["path"] == "src/a.py"

    async def test_persist_failure_withholds_the_checkpoint(self) -> None:
        """A swallowed write must not report success. The walk itself completed,
        but if the records never landed and the checkpoint advances, the next run
        goes incremental from that SHA and they are never retried."""
        c = make_mock_connector()
        repos = ReposSync(c)

        page = {
            "data": {"project": {"repository": {"paginatedTree": {
                "nodes": [{
                    "trees": {"nodes": [{
                        "name": "src", "path": "src", "sha": "t1", "type": "tree",
                        "webPath": "/ns/project/-/tree/HEAD/src", "webUrl": "https://gitlab.com/x",
                    }]},
                    "blobs": {"nodes": [{
                        "name": "a.py", "path": "src/a.py", "sha": "b1", "type": "blob",
                        "webPath": "/ns/project/-/blob/HEAD/src/a.py", "webUrl": "https://gitlab.com/y",
                    }]},
                }],
                "pageInfo": {"hasNextPage": False, "endCursor": ""},
            }}}}
        }
        res = MagicMock(success=True, error=None, data=json.dumps(page))
        c.runtime.ds_call_async = AsyncMock(return_value=res)
        c.data_entities_processor.on_new_records = AsyncMock(side_effect=Exception("db down"))

        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH) is WalkOutcome.FAILED


# ===========================================================================
# Sync-time file type and skipped-folder decisions
# ===========================================================================


def _blob_node(path: str) -> dict:
    wp = f"/ns/project/-/blob/HEAD/{path}"
    return {"path": path, "name": path.rsplit("/", 1)[-1], "sha": "s1", "webPath": wp, "webUrl": f"https://gitlab.com{wp}"}


async def _built(path: str) -> object:
    c = make_mock_connector()
    repos = ReposSync(c)
    repos._process_records = AsyncMock()
    await repos.build_code_file_records([_blob_node(path)], _PROJECT_ID, _PROJECT_PATH)
    [update] = repos._process_records.call_args.args[0]
    return update.record


class TestTypeGateAtSync:
    async def test_unsupported_at_sync(self) -> None:
        """A file whose type indexing refuses is stored with the indexer's status and reason, and no event is asked for."""
        from app.config.constants.arangodb import ProgressStatus
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            save_would_publish,
        )
        from app.utils.user_errors import unsupported_file_type

        refused = await _built("asn/x.asn")
        accepted = await _built("src/a.py")

        assert refused.indexing_status == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
        assert refused.extraction_status == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
        assert refused.reason == unsupported_file_type("asn")
        assert save_would_publish(refused, None) is False
        assert accepted.indexing_status != ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
        assert accepted.reason is None
        assert save_would_publish(accepted, None) is True

    async def test_a_file_the_connector_does_not_index_stays_off_not_refused(self) -> None:
        """AUTO_INDEX_OFF is the admin's choice and is kept as it is: the type decision is the indexer's, taken when a person indexes it."""
        from app.config.constants.arangodb import ProgressStatus

        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()
        repos._code_files_indexing_enabled = MagicMock(return_value=False)
        await repos.build_code_file_records([_blob_node("asn/x.asn")], _PROJECT_ID, _PROJECT_PATH)
        [update] = repos._process_records.call_args.args[0]

        assert update.record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
        assert update.record.reason is None

    def test_gate_contract(self) -> None:
        """The sync-time decision equals the indexer's over every extension the registry knows, and some it does not."""
        from app.config import file_types
        from app.connectors.sources.gitlab.repos import sync_time_refusal
        from app.utils.user_errors import unsupported_file_type

        extensions = {e for ft in file_types.FILE_TYPES for e in ft.extensions}
        extensions |= set(file_types.REPO_CODE_EXTENSIONS)
        extensions |= {"asn", "so", "gz", "zzz", "PNG", "PdF", ""}
        assert len(extensions) > 100
        for ext in sorted(extensions):
            name = f"file.{ext}" if ext else "Makefile"
            # What the record handler passes for a CODE_FILE (services/messaging/kafka/handlers/record.py).
            code_file_extension = name.rsplit(".", 1)[-1].lower() if "." in name else None
            decision = file_types.gate_decision(
                mime="text/plain", extension=ext or "unknown", record_name=name, is_code_file=True,
                code_file_extension=code_file_extension, file_path=f"d/{name}", size_bytes=None, disabled=frozenset(),
            )
            expected = None if decision.supported else unsupported_file_type(decision.judged_extension)
            assert sync_time_refusal(name, f"d/{name}") == expected, ext

    async def test_reenable_requeues(self) -> None:
        """The existing re-queue takes back a record the sync refused, and only through the status the sync wrote.

        The migration reads the page of FILE_TYPE_NOT_SUPPORTED records (``list_unsupported_page``) and selects from it by the
        gate; here the page is what the store would return for the records the sync built, so a sync that left a refused file
        queued puts nothing on the page and nothing is taken back."""
        from app.config import file_types
        from app.config.constants.arangodb import ProgressStatus
        from app.migrations.file_type_requeue.migration import is_selected

        records = [await _built("asn/x.asn"), await _built("src/a.py")]
        page = [r for r in records if r.indexing_status == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value]
        rows = {r.id: {"mimeType": r.mime_type, "reason": r.reason} for r in page}
        assert [r.record_name for r in page] == ["x.asn"]
        assert [is_selected(r, rows[r.id], frozenset()) for r in page] == [(False, None)]  # still refused today

        def registry_learns_the_type(**kw: object) -> file_types.GateDecision:
            return file_types.GateDecision(True, kw["code_file_extension"], None)

        with patch.object(file_types, "gate_decision", side_effect=registry_learns_the_type):
            picked = [r.record_name for r in page if is_selected(r, rows[r.id], frozenset()) == (True, None)]
        assert picked == ["x.asn"]


class TestSkippedTreeFolders:
    async def test_skipped_tree_folders(self) -> None:
        """A new full sync creates no folder record inside a skipped tree, and does not count one as walked."""
        c = make_mock_connector()
        repos = ReposSync(c)
        trees = [
            ("src", "src"), ("vendor", "vendor"), ("a", "a"), ("node_modules", "a/node_modules"), ("x", "a/node_modules/x"),
            ("lib", "src/lib"),
        ]
        page = {"data": {"project": {"repository": {"paginatedTree": {
            "nodes": [{
                "trees": {"nodes": [
                    {"name": n, "path": p, "sha": "t", "type": "tree", "webPath": f"/ns/project/-/tree/HEAD/{p}",
                     "webUrl": "https://gitlab.com/x"} for n, p in trees]},
                "blobs": {"nodes": [_blob_node("src/a.py")]},
            }],
            "pageInfo": {"hasNextPage": False, "endCursor": ""},
        }}}}}
        c.runtime.ds_call_async = AsyncMock(return_value=MagicMock(success=True, error=None, data=json.dumps(page)))
        repos._process_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)

        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH) is WalkOutcome.COMPLETE

        written = [u.external_record_id for call in repos._process_records.await_args_list for u in call.args[0]]
        folders = sorted(w for w in written if "/-/tree/" in w)
        assert folders == sorted(f"/ns/project/-/tree/HEAD/{p}" for p in ("src", "a", "src/lib"))
        # the walk removes what it did not write, so a stored skipped folder goes with it
        seen = repos._remove_unwalked.await_args.args[1]
        assert not any("node_modules" in w or "vendor" in w for w in seen)

    async def test_a_forced_in_folder_keeps_its_record(self) -> None:
        from app.modules.parsers.code_parser.gitattributes import (
            parse_linguist_exclusions,
        )
        from app.modules.parsers.code_parser.path_policy import PathPolicy

        c = make_mock_connector()
        repos = ReposSync(c)
        repos._policy = PathPolicy(linguist=parse_linguist_exclusions("vendor/ours/** -linguist-vendored\n"))
        page = {"data": {"project": {"repository": {"paginatedTree": {
            "nodes": [{"trees": {"nodes": [
                {"name": n, "path": p, "sha": "t", "type": "tree", "webPath": f"/ns/project/-/tree/HEAD/{p}", "webUrl": "u"}
                for n, p in (("vendor", "vendor"), ("ours", "vendor/ours"), ("theirs", "vendor/theirs"))]},
                "blobs": {"nodes": []}}],
            "pageInfo": {"hasNextPage": False, "endCursor": ""},
        }}}}}
        c.runtime.ds_call_async = AsyncMock(return_value=MagicMock(success=True, error=None, data=json.dumps(page)))
        repos._process_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)

        await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH)

        written = sorted(u.external_record_id for call in repos._process_records.await_args_list for u in call.args[0])
        assert written == ["/ns/project/-/tree/HEAD/vendor", "/ns/project/-/tree/HEAD/vendor/ours"]


class TestWalkWithSkippedTreesOnly:
    @staticmethod
    def _tree_only_page(paths: list[str]) -> MagicMock:
        page = {"data": {"project": {"repository": {"paginatedTree": {
            "nodes": [{"trees": {"nodes": [
                {"name": p.rsplit("/", 1)[-1], "path": p, "sha": "t", "type": "tree",
                 "webPath": f"/ns/project/-/tree/HEAD/{p}", "webUrl": "u"} for p in paths]}, "blobs": {"nodes": []}}],
            "pageInfo": {"hasNextPage": False, "endCursor": ""},
        }}}}}
        return MagicMock(success=True, error=None, data=json.dumps(page))

    async def test_a_tree_of_skipped_folders_alone_is_not_an_empty_answer(self) -> None:
        """Folders the rules skip still count as walked: a repository holding only such a folder must not read as empty."""
        c = make_mock_connector()
        repos = ReposSync(c)
        c.runtime.ds_call_async = AsyncMock(return_value=self._tree_only_page(["node_modules"]))
        repos._process_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)
        repos._keep_stored_code = AsyncMock()

        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH) is WalkOutcome.COMPLETE

        c.runtime.ds_call.assert_not_awaited()  # the root listing that checks an empty answer was not needed
        repos._keep_stored_code.assert_not_awaited()
        c.note_sync_problem.assert_not_called()

    async def test_unknown_rules_keep_every_walked_folder(self) -> None:
        """A failed .gitattributes read must not drop the folders it may force in: the walk judges no folder then."""
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._rules_known = False
        c.runtime.ds_call_async = AsyncMock(return_value=self._tree_only_page(["vendor", "vendor/ours", "node_modules", "src"]))
        repos._process_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)

        await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH)

        seen = repos._remove_unwalked.await_args.args[1]
        assert seen == {f"/ns/project/-/tree/HEAD/{p}" for p in ("vendor", "vendor/ours", "node_modules", "src")}


class TestEmptyAnswerPrunesOnlyWhenProvenEmpty:
    @staticmethod
    def _world(listing: object) -> tuple[MagicMock, ReposSync]:
        c = make_mock_connector()
        repos = ReposSync(c)
        empty = MagicMock(success=True, error=None, data=json.dumps(
            {"data": {"project": {"repository": {"paginatedTree": {}}}}}))
        c.runtime.ds_call_async = AsyncMock(return_value=empty)
        c.runtime.ds_call = AsyncMock(return_value=listing)
        repos._remove_unwalked = AsyncMock(return_value=True)
        repos._keep_stored_code = AsyncMock()
        return c, repos

    async def test_empty_walk_no_prune(self) -> None:
        """The tree answer is empty but REST lists entries: nothing is pruned, the checkpoint is withheld, the run says so."""
        c, repos = self._world(MagicMock(success=True, data=[{"name": "README.md"}]))

        outcome = await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH, "abc123")

        assert outcome is WalkOutcome.FAILED_NOTED
        repos._remove_unwalked.assert_not_awaited()
        repos._keep_stored_code.assert_awaited_once()
        c.note_sync_problem.assert_called_once()

    @pytest.mark.parametrize("listing", [MagicMock(success=False, data=None), RuntimeError("down")])
    async def test_a_listing_that_cannot_say_does_not_prune(self, listing: object) -> None:
        c, repos = self._world(MagicMock())
        c.runtime.ds_call = AsyncMock(side_effect=listing) if isinstance(listing, Exception) else AsyncMock(return_value=listing)

        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH, "abc123") is WalkOutcome.FAILED_NOTED
        repos._remove_unwalked.assert_not_awaited()

    async def test_proven_empty_prunes(self) -> None:
        _c, repos = self._world(MagicMock(success=True, data=[]))

        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH, "abc123") is WalkOutcome.COMPLETE
        repos._remove_unwalked.assert_awaited_once_with(_PROJECT_ID, set())


# ===========================================================================
# build_code_file_records tests
# ===========================================================================


class TestBuildCodeFileRecords:
    def _blob_node(
        self,
        path: str,
        name: str | None = None,
        sha: str = "sha123",
        web_path: str | None = None,
        web_url: str | None = None,
    ) -> dict:
        n = name or path.rsplit("/", 1)[-1]
        wp = web_path or f"/ns/project/-/blob/HEAD/{path}"
        return {
            "path": path,
            "name": n,
            "sha": sha,
            "webPath": wp,
            "webUrl": web_url or f"https://gitlab.com{wp}",
        }

    async def test_creates_code_file_record(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()

        await repos.build_code_file_records(
            [self._blob_node("src/main.py")], _PROJECT_ID, _PROJECT_PATH
        )
        repos._process_records.assert_called_once()
        updates = repos._process_records.call_args.args[0]
        assert len(updates) == 1
        assert updates[0].record.record_name == "main.py"
        assert updates[0].record.extension == "py"
        assert updates[0].record.to_kafka_record()["extension"] == "py"

    async def test_updated_at_is_taken_at_build_time(self) -> None:
        """A content change must carry a fresh `updatedAtTimestamp`, or the code
        edge build's watermark skips the file and keeps its removed CALLS edges.
        The model's default_factory stamps it when the record is built."""
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()

        before = int(time.time() * 1000)
        await repos.build_code_file_records(
            [self._blob_node("src/main.py")], _PROJECT_ID, _PROJECT_PATH
        )

        record = repos._process_records.call_args.args[0][0].record
        assert record.updated_at >= before
        assert record.to_arango_base_record()["updatedAtTimestamp"] >= before

    async def test_dotfile_blob_skipped(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()

        await repos.build_code_file_records(
            [self._blob_node(".env", name=".env")], _PROJECT_ID, _PROJECT_PATH
        )
        repos._process_records.assert_not_called()

    async def test_missing_web_path_skipped(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()

        node = {"path": "src/a.py", "name": "a.py", "sha": "abc", "webPath": None, "webUrl": None}
        await repos.build_code_file_records([node], _PROJECT_ID, _PROJECT_PATH)
        repos._process_records.assert_not_called()

    async def test_code_files_indexing_disabled_sets_auto_index_off(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()

        # Disable code files indexing
        repos._code_files_indexing_enabled = MagicMock(return_value=False)

        await repos.build_code_file_records(
            [self._blob_node("src/main.py")], _PROJECT_ID, _PROJECT_PATH
        )
        updates = repos._process_records.call_args.args[0]
        from app.config.constants.arangodb import ProgressStatus
        assert updates[0].record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    async def test_test_file_syncs_but_is_not_indexed_by_default(self) -> None:
        """A test file still becomes a record; only its content indexing is off."""
        from app.config.constants.arangodb import ProgressStatus

        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()

        await repos.build_code_file_records(
            [self._blob_node("tests/test_main.py")], _PROJECT_ID, _PROJECT_PATH
        )
        record = repos._process_records.call_args.args[0][0].record
        assert record.file_role == "test"
        assert record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    async def test_test_file_stays_off_when_filters_exist_without_a_row(self) -> None:
        """A pre-existing filter config with no ``test_files`` row must not
        fall back to the generic default-True and start indexing tests."""
        from app.config.constants.arangodb import ProgressStatus
        from app.connectors.core.registry.filters import FilterCollection

        c = make_mock_connector()
        c.indexing_filters = FilterCollection()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()
        assert repos._code_files_indexing_enabled() is True
        assert repos._test_files_indexing_enabled() is False

        await repos.build_code_file_records(
            [self._blob_node("src/main.py"), self._blob_node("tests/test_main.py")],
            _PROJECT_ID,
            _PROJECT_PATH,
        )
        by_path = {u.record.file_path: u.record for u in repos._process_records.call_args.args[0]}
        assert by_path["tests/test_main.py"].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
        assert by_path["src/main.py"].indexing_status != ProgressStatus.AUTO_INDEX_OFF.value

    async def test_test_file_is_indexed_once_the_filter_is_on(self) -> None:
        from app.config.constants.arangodb import ProgressStatus

        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()
        repos._test_files_indexing_enabled = MagicMock(return_value=True)

        await repos.build_code_file_records(
            [self._blob_node("tests/test_main.py")], _PROJECT_ID, _PROJECT_PATH
        )
        record = repos._process_records.call_args.args[0][0].record
        assert record.indexing_status != ProgressStatus.AUTO_INDEX_OFF.value

    async def test_nested_file_sets_parent_external_record_id(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()

        await repos.build_code_file_records(
            [self._blob_node("src/sub/file.py")], _PROJECT_ID, _PROJECT_PATH
        )
        updates = repos._process_records.call_args.args[0]
        assert updates[0].record.parent_external_record_id is not None
        assert "/-/tree/" in updates[0].record.parent_external_record_id

    async def test_root_level_file_has_no_parent(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()

        await repos.build_code_file_records(
            [self._blob_node("root.py")], _PROJECT_ID, _PROJECT_PATH
        )
        updates = repos._process_records.call_args.args[0]
        assert updates[0].record.parent_external_record_id is None

    async def test_blob_record_leaves_version_to_the_processor(self) -> None:
        """The connector always emits 0; _process_record carries the stored version forward."""
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock()

        await repos.build_code_file_records(
            [self._blob_node("src/main.py")], _PROJECT_ID, _PROJECT_PATH
        )
        updates = repos._process_records.call_args.args[0]
        assert updates[0].record.version == 0


# ===========================================================================
# cancel_timestamp_backfill / schedule_timestamp_backfill
# ===========================================================================


class TestTimestampBackfill:
    async def test_cancel_backfill_when_none_is_noop(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        c._code_file_timestamp_backfill_task = None

        await repos.cancel_timestamp_backfill()
        # No error raised

    async def test_cancel_backfill_cancels_running_task(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)

        task = MagicMock()
        task.done = MagicMock(return_value=False)
        task.cancel = MagicMock()
        c._code_file_timestamp_backfill_task = task

        with patch("app.connectors.sources.gitlab.repos.asyncio.gather", new=AsyncMock()):
            await repos.cancel_timestamp_backfill()
        task.cancel.assert_called_once()

    def test_schedule_backfill_creates_task(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._backfill_code_file_timestamps_after_sync = AsyncMock()

        with patch("app.connectors.sources.gitlab.repos.asyncio") as mock_asyncio:
            mock_task = MagicMock()
            mock_asyncio.create_task = MagicMock(return_value=mock_task)
            repos.schedule_timestamp_backfill()
            mock_asyncio.create_task.assert_called_once()


# ===========================================================================
# Full sync failure does not advance checkpoint
# ===========================================================================


class TestFullSyncFailureNoCheckpoint:
    async def test_full_sync_failure_skips_checkpoint_update(self) -> None:
        """When full sync fails (returns False), checkpoint not advanced."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        repos = ReposSync(c)
        repos._get_code_repo_checkpoint = AsyncMock(return_value=(None, None, None))
        repos._sync_repo_full = AsyncMock(return_value=WalkOutcome.FAILED)
        repos._update_code_repo_checkpoint = AsyncMock()

        # Branch call succeeds
        branch_data = MagicMock()
        branch_data.commit = {"id": "abc123"}
        br = MagicMock(success=True, data=branch_data, error=None)
        c.runtime.ds_call = AsyncMock(return_value=br)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._update_code_repo_checkpoint.assert_not_called()


# ===========================================================================
# _fetch_entries_page — error path
# ===========================================================================


class TestFetchEntriesPageRetry:
    async def test_transient_failure_then_success_continues(self) -> None:
        """One flaky page must not abort a walk of a huge repository: the page
        is retried and the walk carries on."""
        c = make_mock_connector()
        repos = ReposSync(c)

        page = {
            "data": {"project": {"repository": {"paginatedTree": {
                "nodes": [{"trees": {"nodes": []}, "blobs": {"nodes": [{
                    "name": "a.py", "path": "a.py", "sha": "b1", "type": "blob",
                    "webPath": "/ns/project/-/blob/HEAD/a.py", "webUrl": "https://gitlab.com/y",
                }]}}],
                "pageInfo": {"hasNextPage": False, "endCursor": ""},
            }}}}
        }
        ok_res = MagicMock(success=True, error=None, data=json.dumps(page))
        fail_res_ = MagicMock(success=False, error="ReadTimeout: ", data=None)
        c.runtime.ds_call_async = AsyncMock(side_effect=[fail_res_, ok_res])
        repos._process_records = AsyncMock()
        repos.build_code_file_records = AsyncMock()

        result = await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH)

        assert result is WalkOutcome.COMPLETE
        assert c.runtime.ds_call_async.await_count == 2
        repos.build_code_file_records.assert_awaited_once()

    async def test_graphql_errors_abort_without_retry(self) -> None:
        """A GraphQL ``errors`` payload is semantic (permissions / query shape);
        retrying cannot change it, so the walk aborts on the first attempt."""
        c = make_mock_connector()
        repos = ReposSync(c)

        err_res = MagicMock(success=True, error=None,
                            data=json.dumps({"errors": [{"message": "forbidden"}]}))
        c.runtime.ds_call_async = AsyncMock(return_value=err_res)

        kind, trees, blobs, page_info = await repos._fetch_entries_page(_PROJECT_PATH, _PROJECT_ID, "")
        assert kind == "abort"
        assert c.runtime.ds_call_async.await_count == 1

    async def test_persistent_transport_failure_aborts_after_max_attempts(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)

        c.runtime.ds_call_async = AsyncMock(return_value=MagicMock(success=False, error="boom", data=None))

        kind, trees, blobs, page_info = await repos._fetch_entries_page(_PROJECT_PATH, _PROJECT_ID, "")
        assert kind == "abort"
        assert c.runtime.ds_call_async.await_count == repos_module._GITLAB_TREE_PAGE_MAX_ATTEMPTS


class TestFetchEntriesPageError:
    async def test_ds_call_async_raises_returns_abort(self) -> None:
        """When ds_call_async raises, _fetch_entries_page returns abort."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        repos = ReposSync(c)

        c.runtime.ds_call_async = AsyncMock(side_effect=Exception("GraphQL error"))

        kind, trees, blobs, page_info = await repos._fetch_entries_page(_PROJECT_PATH, _PROJECT_ID, "")
        assert kind == "abort"
        assert trees == []
        assert blobs == []

    async def test_api_failure_returns_abort(self) -> None:
        """When ds_call_async returns failure, _fetch_entries_page returns abort."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        repos = ReposSync(c)

        fail_res = MagicMock(success=False, data=None, error="network error")
        c.runtime.ds_call_async = AsyncMock(return_value=fail_res)

        kind, trees, blobs, page_info = await repos._fetch_entries_page(_PROJECT_PATH, _PROJECT_ID, "")
        assert kind == "abort"


def _tree_res(tree: dict | None, *, project: bool = True, repository: bool = True) -> MagicMock:
    """A tree-page response; ``project``/``repository`` False null that level instead."""
    body: dict = {"paginatedTree": tree}
    body = {"repository": body if repository else None}
    body = {"data": {"project": body if project else None}}
    return MagicMock(success=True, error=None, data=json.dumps(body))


def _blob_page(name: str, has_next: bool, cursor: str = "") -> dict:
    return {
        "nodes": [{"trees": {"nodes": []}, "blobs": {"nodes": [{
            "name": name, "path": name, "sha": f"sha-{name}", "type": "blob",
            "webPath": f"/ns/project/-/blob/HEAD/{name}", "webUrl": "https://gitlab.com/y",
        }]}}],
        "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
    }


class TestTreeWalkCannotVouch:
    """A walk whose answers cannot vouch for the whole tree never counts as complete,
    so _remove_unwalked does not delete files GitLab still has."""

    async def test_missing_project_in_tree_answer_aborts(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        c.runtime.ds_call_async = AsyncMock(return_value=_tree_res(None, project=False))
        repos.build_code_file_records = AsyncMock()
        repos._remove_unwalked = AsyncMock(return_value=True)

        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH) is WalkOutcome.FAILED
        repos.build_code_file_records.assert_not_awaited()
        repos._remove_unwalked.assert_not_awaited()

    @pytest.mark.parametrize(
        "res_kwargs",
        [{"repository": False}, {}],
        ids=["repository-null", "paginated-tree-null"],
    )
    async def test_missing_repository_or_tree_aborts(self, res_kwargs: dict) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        c.runtime.ds_call_async = AsyncMock(return_value=_tree_res(None, **res_kwargs))
        repos._remove_unwalked = AsyncMock(return_value=True)

        kind, *_ = await repos._fetch_entries_page_once(_PROJECT_PATH, _PROJECT_ID, "")
        assert kind == "abort"
        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH) is WalkOutcome.FAILED
        repos._remove_unwalked.assert_not_awaited()

    async def test_missing_tree_on_a_later_page_aborts_before_removal(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        c.runtime.ds_call_async = AsyncMock(side_effect=[
            _tree_res(_blob_page("a.py", True, "c1")),
            _tree_res(None, project=False),
        ])
        repos.build_code_file_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)

        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH) is WalkOutcome.FAILED
        repos._remove_unwalked.assert_not_awaited()

    async def test_empty_page_with_more_to_follow_is_retried(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        c.runtime.ds_call_async = AsyncMock(side_effect=[
            _tree_res(_blob_page("a.py", True, "c1")),
            _tree_res({"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c2"}}),
            _tree_res(_blob_page("b.py", False)),
        ])
        repos.build_code_file_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)

        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH) is WalkOutcome.COMPLETE
        assert c.runtime.ds_call_async.await_count == 3
        assert c.runtime.ds_call_async.await_args_list[2].kwargs["after_cursor"] == "c1"
        persisted = [call.args[0][0]["path"] for call in repos.build_code_file_records.await_args_list]
        assert persisted == ["a.py", "b.py"]
        repos._remove_unwalked.assert_awaited_once_with(
            _PROJECT_ID, {"/ns/project/-/blob/HEAD/a.py", "/ns/project/-/blob/HEAD/b.py"},
        )

    @pytest.mark.parametrize("end_cursor", ["c2", None])
    async def test_empty_page_that_keeps_saying_more_follow_aborts(self, end_cursor: str | None) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        empty_more = _tree_res({"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": end_cursor}})
        c.runtime.ds_call_async = AsyncMock(
            side_effect=[_tree_res(_blob_page("a.py", True, "c1"))]
            + [empty_more] * repos_module._GITLAB_TREE_PAGE_MAX_ATTEMPTS,
        )
        repos.build_code_file_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)

        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH) is WalkOutcome.FAILED
        assert c.runtime.ds_call_async.await_count == 1 + repos_module._GITLAB_TREE_PAGE_MAX_ATTEMPTS
        repos._remove_unwalked.assert_not_awaited()

    async def test_empty_last_page_still_ends_the_walk(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        c.runtime.ds_call_async = AsyncMock(side_effect=[
            _tree_res(_blob_page("a.py", True, "c1")),
            _tree_res({"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": ""}}),
        ])
        repos.build_code_file_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)

        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH) is WalkOutcome.COMPLETE
        assert c.runtime.ds_call_async.await_count == 2
        repos._remove_unwalked.assert_awaited_once_with(_PROJECT_ID, {"/ns/project/-/blob/HEAD/a.py"})


# ===========================================================================
# Module-level static helpers
# ===========================================================================


class TestModuleLevelHelpers:
    def test_branch_head_commit_sha_dict_path(self) -> None:
        """_branch_head_commit_sha returns SHA when commit is a dict."""
        from app.connectors.sources.gitlab.repos import _branch_head_commit_sha
        branch_data = MagicMock()
        branch_data.commit = {"id": "abc123"}
        result = _branch_head_commit_sha(branch_data)
        assert result == "abc123"

    def test_branch_head_commit_sha_none_commit(self) -> None:
        """_branch_head_commit_sha returns None when commit is None."""
        from app.connectors.sources.gitlab.repos import _branch_head_commit_sha
        branch_data = MagicMock()
        branch_data.commit = None
        result = _branch_head_commit_sha(branch_data)
        assert result is None

    def test_gitlab_timestamp_to_ms_valid(self) -> None:
        """ISO timestamp string is converted to epoch ms."""
        from app.connectors.sources.gitlab.repos import _gitlab_timestamp_to_ms
        result = _gitlab_timestamp_to_ms("2024-01-01T00:00:00Z")
        assert isinstance(result, int)
        assert result > 0

    def test_gitlab_timestamp_to_ms_none(self) -> None:
        """None input returns None."""
        from app.connectors.sources.gitlab.repos import _gitlab_timestamp_to_ms
        result = _gitlab_timestamp_to_ms(None)
        assert result is None

    def test_gitlab_timestamp_to_ms_datetime(self) -> None:
        """datetime object is converted to epoch ms."""
        from datetime import datetime, timezone
        from app.connectors.sources.gitlab.repos import _gitlab_timestamp_to_ms
        dt = datetime(2024, 1, 1, tzinfo=timezone.utc)
        result = _gitlab_timestamp_to_ms(dt)
        assert isinstance(result, int)
        assert result == 1704067200000

    def test_repo_path_from_blob_web_url_valid(self) -> None:
        """Valid blob URL returns repo-relative path."""
        from app.connectors.sources.gitlab.repos import _repo_path_from_blob_web_url
        url = "https://gitlab.com/ns/project/-/blob/main/src/file.py"
        result = _repo_path_from_blob_web_url(url)
        assert result == "src/file.py"

    def test_repo_path_from_blob_web_url_none(self) -> None:
        """None URL returns None."""
        from app.connectors.sources.gitlab.repos import _repo_path_from_blob_web_url
        assert _repo_path_from_blob_web_url(None) is None

    def test_pagination_stop_on_no_next(self) -> None:
        """_should_continue_repo_tree_pagination returns False when hasNextPage=False."""
        from app.connectors.sources.gitlab.repos import _should_continue_repo_tree_pagination
        cont, cursor = _should_continue_repo_tree_pagination({"hasNextPage": False, "endCursor": "abc"})
        assert cont is False

    def test_pagination_continue_on_next(self) -> None:
        """_should_continue_repo_tree_pagination returns True when hasNextPage=True."""
        from app.connectors.sources.gitlab.repos import _should_continue_repo_tree_pagination
        cont, cursor = _should_continue_repo_tree_pagination({"hasNextPage": True, "endCursor": "cursor1"})
        assert cont is True
        assert cursor == "cursor1"

    def test_pagination_continues_on_a_page_with_no_folders(self) -> None:
        """A page of files and zero folders is ordinary mid-walk output, not the
        end of the repository — the walk must not stop there."""
        from app.connectors.sources.gitlab.repos import _should_continue_repo_tree_pagination
        cont, cursor = _should_continue_repo_tree_pagination({"hasNextPage": True, "endCursor": "cursor2"})
        assert cont is True
        assert cursor == "cursor2"
