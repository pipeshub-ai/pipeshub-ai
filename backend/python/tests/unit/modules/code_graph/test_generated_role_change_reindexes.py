"""CG40 repro: a file whose generated role changes while its bytes do not is not re-indexed (GitHub and GitLab).

Two halves, both needed:
- selection: a root `.gitattributes` edit leaves the files it re-roles unvisited (no walk follows);
- save key: when a walk does visit them, the save keys on the blob sha alone, so the stored outcome
  (full vs symbols-only) is kept.
The ``control`` tests must pass on main and after the fix (no re-index loop for an unchanged outcome).
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.content_cache.types import StoredRow
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
    save_would_publish,
)
from app.models.entities import Record
from app.modules.parsers.code_parser.file_role import FileRole
from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions
from app.modules.parsers.code_parser.path_policy import PathPolicy
from app.utils.user_errors import GENERATED_SYMBOLS_ONLY

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

PATH = "api/client.ts"
MARK = f"{PATH} linguist-generated\n"


# --- builders: the record each connector would save for an unchanged blob ---------------------------------------------------

def _github_record(*, marked: bool, generated_ok: bool):  # noqa: ANN202
    from app.connectors.sources.github_teams.repos import ReposSync
    from tests.unit.connectors.sources.test_github_teams.conftest import (
        make_mock_connector,
        make_repo,
    )

    sync = ReposSync(make_mock_connector())
    sync._policy = PathPolicy(linguist=parse_linguist_exclusions(MARK if marked else ""), generated_ok=generated_ok)
    return sync._build_code_file_record(make_repo(repo_id=1), PATH, "blob-1", True, False)


def _gitlab_record(*, marked: bool, generated_ok: bool):  # noqa: ANN202
    from app.connectors.sources.gitlab.repos import ReposSync
    from tests.unit.connectors.sources.test_gitlab.conftest import make_mock_connector

    c = make_mock_connector()
    c.data_entities_processor.org_id = "org-1"
    sync = ReposSync(c)
    sync._policy = PathPolicy(linguist=parse_linguist_exclusions(MARK if marked else ""), generated_ok=generated_ok)
    return sync._build_blob_record(
        file_name="client.ts", file_path=PATH, external_record_id=f"/g/p/-/blob/HEAD/{PATH}", weburl=None, blob_sha="blob-1",
        external_group_id="7-code-repository", parent_external_record_id=None, code_files_enabled=True, test_files_enabled=False,
    )


BUILDERS = pytest.mark.parametrize("build", [_github_record, _gitlab_record], ids=["github", "gitlab"])


def _row(incoming, *, symbols_only: bool, role: FileRole) -> StoredRow:
    """The stored row of the same blob, indexed (COMPLETED) full or symbols-only, with its stored role."""
    return StoredRow(
        record_id="r1", path=PATH.encode(), sha=incoming.external_revision_id, status=ProgressStatus.COMPLETED.value,
        placeholder=False, trashed=False, delete_source=None, origin=incoming.origin.value if hasattr(incoming.origin, "value") else incoming.origin,
        revision=incoming.external_revision_id, mime=incoming.mime_type, name=incoming.record_name,
        reason=GENERATED_SYMBOLS_ONLY if symbols_only else None, role=role.value,
    )


def _stored_record(incoming, *, symbols_only: bool) -> Record:
    """The stored row as the transactional save reads it (a base Record)."""
    return Record(
        id="r1", org_id=incoming.org_id, record_name=incoming.record_name, record_type=incoming.record_type,
        external_record_id=incoming.external_record_id, external_revision_id=incoming.external_revision_id, version=0,
        origin=incoming.origin, connector_name=incoming.connector_name, connector_id=incoming.connector_id,
        mime_type=incoming.mime_type, indexing_status=ProgressStatus.COMPLETED.value,
        reason=GENERATED_SYMBOLS_ONLY if symbols_only else None,
    )


# --- save key ----------------------------------------------------------------------------------------------------------------

@BUILDERS
def test_a_linguist_generated_mark_added_to_an_embedded_file_reindexes_it(build) -> None:
    incoming = build(marked=True, generated_ok=True)
    assert incoming.file_role == FileRole.GENERATED.value
    # GitHub git walk: the classifier's answer (HOLD = content placed, saved, published)
    assert save_would_publish(incoming, _row(incoming, symbols_only=False, role=FileRole.SOURCE)), "kept full-indexed under the new role"
    # GitHub API walk and every GitLab walk: the transactional save
    saved = DataSourceEntitiesProcessor._saved_indexing(incoming, _stored_record(incoming, symbols_only=False), reindex_restored=False)
    assert saved.final_status == ProgressStatus.NOT_STARTED.value, saved


@BUILDERS
def test_a_linguist_generated_mark_removed_from_a_symbols_only_file_reindexes_it(build) -> None:
    incoming = build(marked=False, generated_ok=True)
    assert incoming.file_role == FileRole.SOURCE.value
    assert save_would_publish(incoming, _row(incoming, symbols_only=True, role=FileRole.GENERATED)), "kept symbols-only (no vectors)"


@BUILDERS
def test_turning_the_switch_off_reindexes_a_symbols_only_file(build) -> None:
    incoming = build(marked=False, generated_ok=False)
    assert save_would_publish(incoming, _row(incoming, symbols_only=True, role=FileRole.SOURCE)), "kept symbols-only with the switch off"


@BUILDERS
def test_control_an_unchanged_outcome_is_not_reindexed(build) -> None:
    marked = build(marked=True, generated_ok=True)
    assert not save_would_publish(marked, _row(marked, symbols_only=True, role=FileRole.GENERATED))
    plain = build(marked=False, generated_ok=True)
    assert not save_would_publish(plain, _row(plain, symbols_only=False, role=FileRole.SOURCE))
    # a header-detected file (role source, symbols-only by its header) must not loop with the switch on
    assert not save_would_publish(plain, _row(plain, symbols_only=True, role=FileRole.SOURCE))


@pytest.mark.parametrize(
    ("generated_ok", "role", "stored_status", "stored_reason"),
    [
        (True, FileRole.GENERATED, ProgressStatus.COMPLETED.value, GENERATED_SYMBOLS_ONLY),  # after R1
        (True, FileRole.SOURCE, ProgressStatus.COMPLETED.value, None),  # after R3 (role rewritten to source)
        (False, FileRole.SOURCE, ProgressStatus.COMPLETED.value, None),  # after R2, nested-kept file indexed in full
        (False, FileRole.SOURCE, ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, "GENERATED_FILE_SKIPPED"),  # after R2, header file
        (True, FileRole.GENERATED, ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, None),  # refused: never COMPLETED, no R1 loop
    ],
)
def test_no_loop_the_second_sync_saves_nothing(generated_ok, role, stored_status, stored_reason) -> None:
    incoming = _gitlab_record(marked=role is FileRole.GENERATED, generated_ok=generated_ok)
    assert incoming.file_role == role.value
    row = dataclasses.replace(
        _row(incoming, symbols_only=False, role=role), status=stored_status, reason=stored_reason,
    )
    assert not save_would_publish(incoming, row)


@BUILDERS
def test_switch_off_a_generated_role_stored_full_is_kept(build) -> None:
    """R1 needs the switch on: off, a generated-role file is indexed in full, so re-queueing it would repeat on every save."""
    incoming = build(marked=True, generated_ok=False)
    assert incoming.file_role == FileRole.GENERATED.value
    assert not save_would_publish(incoming, _row(incoming, symbols_only=False, role=FileRole.GENERATED))
    saved = DataSourceEntitiesProcessor._saved_indexing(incoming, _stored_record(incoming, symbols_only=False), reindex_restored=False)
    assert saved.keeps


def test_gitlab_unread_root_rules_leave_the_outcome_alone() -> None:
    """RC2: the API path syncs on a failed root read with no rules; the rule must not re-role every marked file."""
    from app.connectors.sources.gitlab.repos import ReposSync
    from tests.unit.connectors.sources.test_gitlab.conftest import make_mock_connector

    c = make_mock_connector()
    c.data_entities_processor.org_id = "org-1"
    sync = ReposSync(c)
    sync._policy = PathPolicy(linguist=parse_linguist_exclusions(""), generated_ok=True)
    sync._rules_known = False
    incoming = sync._build_blob_record(
        file_name="client.ts", file_path=PATH, external_record_id=f"/g/p/-/blob/HEAD/{PATH}", weburl=None, blob_sha="blob-1",
        external_group_id="7-code-repository", parent_external_record_id=None, code_files_enabled=True, test_files_enabled=False,
    )
    assert incoming._generated_ok is None
    saved = DataSourceEntitiesProcessor._saved_indexing(
        incoming, _stored_record(incoming, symbols_only=True), reindex_restored=False, stored_role=FileRole.GENERATED.value,
    )
    assert saved.keeps and saved.final_status == ProgressStatus.COMPLETED.value


def test_the_switch_flag_is_never_persisted_or_sent() -> None:
    incoming = _github_record(marked=True, generated_ok=True)
    assert incoming._generated_ok is True
    assert incoming.model_copy()._generated_ok is True, "save_would_publish copies the record"
    for out in (incoming.model_dump(), incoming.to_kafka_record(), incoming.to_arango_record(), incoming.to_arango_base_record()):
        assert not any("generated_ok" in str(k).lower() or "generatedok" in str(k).lower() for k in out)


# --- selection: a root .gitattributes edit must lead to a walk ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_github_an_incremental_sync_that_edits_the_root_gitattributes_leaves_the_next_run_to_walk() -> None:
    from app.connectors.sources.github_teams.repos import ReposSync
    from tests.unit.connectors.sources.test_github_teams.conftest import (
        make_mock_connector,
        make_repo,
    )

    sync = ReposSync(make_mock_connector())
    sync._root_linguist = parse_linguist_exclusions(MARK)
    sync._policy = PathPolicy(linguist=sync._root_linguist, generated_ok=True)
    sync._nested = {}
    sync.git.delta = AsyncMock(return_value=({}, {}, {".gitattributes": "new"}))  # api/client.ts is not in the delta
    sync._drop_excluded_changes = lambda *changes: ({}, {}, {}, [])
    await sync._incremental_sync(make_repo(repo_id=1), "from", "to")
    assert not sync._rules_settled, "checkpoint stamped current: api/client.ts is never re-judged"


class _DiffSession:
    """A git session whose difference between any two commits edits the root ``.gitattributes`` and nothing else."""

    head_sha = "new-sha"

    def has_commit(self, sha: str) -> bool:
        return True

    async def diff(self, from_sha: str, to_sha: str) -> AsyncIterator[object]:
        from app.connectors.sources.github_teams.git_source import DiffEntry

        yield DiffEntry(b"M", 0o100644, 0o100644, "1" * 40, "2" * 40, b".gitattributes")


def _code_scheme_writes(c) -> list[dict]:
    from app.connectors.sources.gitlab.code_scheme import code_scheme_key

    return [call.args[1] for call in c.record_sync_point.update_sync_point.await_args_list if call.args[0] == code_scheme_key(10)]


@pytest.mark.asyncio
@pytest.mark.parametrize("via_git", [True, False], ids=["git", "api"])
async def test_gitlab_a_diff_that_edits_the_root_gitattributes_makes_the_next_run_walk(via_git: bool) -> None:
    """RC4 (b): the diff names the root file, so ``walkedRules`` is cleared before the checkpoint advances."""
    from app.connectors.sources.gitlab.code_scheme import FIELD_WALKED_RULES
    from app.connectors.sources.gitlab.repos import ReposSync
    from tests.unit.connectors.sources.test_gitlab.conftest import make_mock_connector

    c = make_mock_connector()
    c.record_sync_point.update_sync_point = AsyncMock()
    sync = ReposSync(c)
    sync._content_step = AsyncMock()
    if via_git:
        assert await sync._sync_repo_incremental_git(_DiffSession(), 10, "ns/project", "old-sha", "new-sha")
    else:
        diffs = [{"old_path": ".gitattributes", "new_path": ".gitattributes"}]
        c.runtime.ds_call = AsyncMock(return_value=SimpleNamespace(success=True, data={"diffs": diffs}, error=None))
        assert await sync._sync_repo_incremental(10, "ns/project", "old-sha", "new-sha")
    assert {FIELD_WALKED_RULES: ""} in [{k: v for k, v in w.items() if k == FIELD_WALKED_RULES} for w in _code_scheme_writes(c)]
    # ... and the next run's walk check reads that as stale: it walks
    c.record_sync_point.read_sync_point = AsyncMock(return_value={FIELD_WALKED_RULES: ""})
    assert not await sync._walked_rules_current(10)


@pytest.mark.asyncio
@pytest.mark.parametrize("via_git", [True, False], ids=["git", "api"])
async def test_gitlab_an_unrelated_diff_keeps_the_walk_stamp(via_git: bool) -> None:
    from app.connectors.sources.gitlab.repos import ReposSync
    from tests.unit.connectors.sources.test_gitlab.conftest import make_mock_connector

    c = make_mock_connector()
    c.record_sync_point.update_sync_point = AsyncMock()
    sync = ReposSync(c)
    sync._content_step = AsyncMock()
    sync._upsert_code_files_by_paths = AsyncMock(return_value=True)
    if via_git:
        session = _DiffSession()

        async def diff(from_sha: str, to_sha: str) -> AsyncIterator[object]:
            from app.connectors.sources.github_teams.git_source import DiffEntry

            yield DiffEntry(b"M", 0o100644, 0o100644, "1" * 40, "2" * 40, b"pkg/.gitattributes_backup")

        session.diff = diff
        await sync._sync_repo_incremental_git(session, 10, "ns/project", "old-sha", "new-sha")
    else:
        diffs = [{"old_path": "x/.gitattributes", "new_path": "x/.gitattributes"}, {"old_path": "a.ts", "new_path": "a.ts"}]
        c.runtime.ds_call = AsyncMock(return_value=SimpleNamespace(success=True, data={"diffs": diffs}, error=None))
        await sync._sync_repo_incremental(10, "ns/project", "old-sha", "new-sha")
    assert _code_scheme_writes(c) == []


@pytest.mark.asyncio
async def test_gitlab_a_cleared_walk_stamp_walks_the_project() -> None:
    from app.connectors.sources.gitlab.code_scheme import FIELD_WALKED_RULES
    from app.connectors.sources.gitlab.repos import LinguistRead, ReposSync, WalkOutcome
    from tests.unit.connectors.sources.test_gitlab.conftest import (
        branch_res,
        make_mock_connector,
    )

    c = make_mock_connector()
    c.record_sync_point.read_sync_point = AsyncMock(return_value={FIELD_WALKED_RULES: ""})
    c.runtime.ds_call = AsyncMock(return_value=branch_res("new-sha"))
    sync = ReposSync(c)
    sync._walked_nested_current = AsyncMock(return_value=True)
    sync._get_code_repo_checkpoint = AsyncMock(return_value=("old-sha", "ns/project", "main"))
    sync._open_git = AsyncMock(return_value=SimpleNamespace(cause="git_off", lasting=False))
    sync._load_linguist_exclusions = AsyncMock(return_value=LinguistRead("rules", rules=parse_linguist_exclusions(MARK)))
    sync._walk_with_resume = AsyncMock(return_value=(WalkOutcome.COMPLETE, "new-sha"))
    sync._update_code_repo_checkpoint = AsyncMock()
    sync._note_folder_policy = AsyncMock()
    sync._note_owed_calls = AsyncMock()
    sync._mark_applying = AsyncMock(return_value=True)
    sync._sync_repo_incremental = AsyncMock(return_value=True)
    await sync.run(10, "ns/project", "main")
    sync._sync_repo_incremental.assert_not_awaited()
    sync._walk_with_resume.assert_awaited_once()
    assert 10 in sync._rules_stale, "the walk's checkpoint write re-stamps walkedRules"


@pytest.mark.asyncio
async def test_the_stored_role_is_read_in_the_transaction_and_a_failed_read_raises() -> None:
    from app.config.constants.arangodb import CollectionNames
    from app.connectors.core.base.data_store.graph_data_store import (
        GraphTransactionStore,
    )

    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={"fileRole": FileRole.GENERATED.value})
    tx = GraphTransactionStore(graph, "txn-1")
    tx.graph_provider = graph  # the scope-field guard wraps the provider when on; the read is the same
    assert await tx.get_code_file_role("r1") == FileRole.GENERATED.value
    graph.get_document.assert_awaited_once_with("r1", CollectionNames.CODE_FILES.value, transaction="txn-1", raise_on_error=True)
    graph.get_document = AsyncMock(return_value=None)
    assert await tx.get_code_file_role("r1") is None
