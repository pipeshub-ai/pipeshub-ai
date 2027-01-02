"""A refused generated file whose mark is removed, a GitLab run under unread root rules,
and the GitLab root-.gitattributes selection the other tests let mutate."""
from __future__ import annotations

import dataclasses

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.content_cache.types import StoredRow
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    save_would_publish,
)
from app.modules.parsers.code_parser.file_role import FileRole
from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions
from app.modules.parsers.code_parser.path_policy import PathPolicy
from app.utils.user_errors import GENERATED_NOT_PARSED, GENERATED_SYMBOLS_ONLY


def _github(path: str, *, marked: bool, generated_ok: bool):  # noqa: ANN202
    from app.connectors.sources.github_teams.repos import ReposSync
    from tests.unit.connectors.sources.test_github_teams.conftest import (
        make_mock_connector,
        make_repo,
    )

    sync = ReposSync(make_mock_connector())
    sync._policy = PathPolicy(linguist=parse_linguist_exclusions(f"{path} linguist-generated\n" if marked else ""), generated_ok=generated_ok)
    assert sync._policy.keeps_file(path), "the connector gives this path a record"
    return sync._build_code_file_record(make_repo(repo_id=1), path, "blob-1", True, False)


def _gitlab(path: str, *, marked: bool, generated_ok: bool, rules_known: bool = True):  # noqa: ANN202
    from app.connectors.sources.gitlab.repos import ReposSync
    from tests.unit.connectors.sources.test_gitlab.conftest import make_mock_connector

    c = make_mock_connector()
    c.data_entities_processor.org_id = "org-1"
    sync = ReposSync(c)
    sync._policy = PathPolicy(linguist=parse_linguist_exclusions(f"{path} linguist-generated\n" if marked else ""), generated_ok=generated_ok)
    sync._rules_known = rules_known
    return sync._build_blob_record(
        file_name=path.rsplit("/", 1)[-1], file_path=path, external_record_id=f"/g/p/-/blob/HEAD/{path}", weburl=None,
        blob_sha="blob-1", external_group_id="7-code-repository", parent_external_record_id=None, code_files_enabled=True,
        test_files_enabled=False,
    )


def _row(incoming, *, status: str, reason: str | None, role: str | None) -> StoredRow:
    return StoredRow(
        record_id="r1", path=incoming.file_path.encode(), sha=incoming.external_revision_id, status=status,
        placeholder=False, trashed=False, delete_source=None,
        origin=incoming.origin.value if hasattr(incoming.origin, "value") else incoming.origin,
        revision=incoming.external_revision_id, mime=incoming.mime_type, name=incoming.record_name, reason=reason, role=role,
    )


# a generated file the code graph could not parse (too many definitions, a timeout) is refused GENERATED_NOT_PARSED
# (FILE_TYPE_NOT_SUPPORTED). Its mark removed, it is source and the indexer indexes it as text.
@pytest.mark.parametrize("build", [_github, _gitlab], ids=["github", "gitlab"])
def test_mark_removed_from_a_refused_generated_file_reindexes_it(build) -> None:
    incoming = build("api/huge_client.ts", marked=False, generated_ok=True)
    assert incoming.file_role == FileRole.SOURCE.value
    row = _row(incoming, status=ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, reason=GENERATED_NOT_PARSED,
               role=FileRole.GENERATED.value)
    assert save_would_publish(incoming, row), "stays FILE_TYPE_NOT_SUPPORTED although it is no longer generated"


@pytest.mark.parametrize("build", [_github, _gitlab], ids=["github", "gitlab"])
def test_switch_off_reindexes_a_refused_generated_file(build) -> None:
    """Off, the indexer never refuses GENERATED_NOT_PARSED: the refusal was the switch's outcome (a header-detected file: a
    marked one has no record with the switch off)."""
    incoming = build("api/huge_client.ts", marked=False, generated_ok=False)
    row = _row(incoming, status=ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, reason=GENERATED_NOT_PARSED,
               role=FileRole.SOURCE.value)
    assert save_would_publish(incoming, row)


@pytest.mark.parametrize("build", [_github, _gitlab], ids=["github", "gitlab"])
def test_a_header_detected_refused_file_is_kept(build) -> None:
    """Refused by its header (stored role source): nothing changed, so no re-index (it would be refused again, every sync)."""
    incoming = build("api/huge_client.ts", marked=False, generated_ok=True)
    row = _row(incoming, status=ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, reason=GENERATED_NOT_PARSED,
               role=FileRole.SOURCE.value)
    assert not save_would_publish(incoming, row)


@pytest.mark.asyncio
async def test_mark_removed_from_a_refused_generated_file_reindexes_through_the_transactional_save() -> None:
    from tests.unit.modules.code_graph.test_generated_role_save_paths import (
        _save,
        _stored,
        _upserted,
    )

    incoming = _gitlab("api/huge_client.ts", marked=False, generated_ok=True)
    stored = _stored(incoming, symbols_only=False)
    stored.indexing_status, stored.reason = ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, GENERATED_NOT_PARSED
    tx, _ = await _save(incoming, stored, FileRole.GENERATED.value)
    tx.get_code_file_role.assert_awaited_once()
    assert _upserted(tx)[0].indexing_status == ProgressStatus.NOT_STARTED.value


# a GitLab run whose root .gitattributes read failed must not store the marked file as source: when the mark is later
# really removed, R3 reads the stored role and would keep the file symbols-only (no vectors) for good.
def test_a_failed_read_run_keeps_the_stored_role() -> None:
    during_failure = _gitlab("api/client.ts", marked=False, generated_ok=True, rules_known=False)
    assert "fileRole" not in during_failure.to_arango_record(), "the stores merge a code-file write: no key keeps the stored role"
    assert "fileRole" in _gitlab("api/client.ts", marked=False, generated_ok=True).to_arango_record()


def test_a_failed_read_run_does_not_hide_a_later_mark_removal() -> None:
    during_failure = _gitlab("api/client.ts", marked=False, generated_ok=True, rules_known=False)
    stored_role = during_failure.to_arango_record().get("fileRole", FileRole.GENERATED.value)  # merged over the marked run's row
    later = _gitlab("api/client.ts", marked=False, generated_ok=True)
    row = _row(later, status=ProgressStatus.COMPLETED.value, reason=GENERATED_SYMBOLS_ONLY, role=stored_role)
    assert save_would_publish(later, row), f"stored role {stored_role!r} after the failed read hides the mark removal"


# Controls
@pytest.mark.parametrize("build", [_github, _gitlab], ids=["github", "gitlab"])
def test_mark_added_to_a_refused_data_file_is_not_requeued(build) -> None:
    incoming = build("api/huge_client.ts", marked=True, generated_ok=True)
    row = _row(incoming, status=ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, reason=GENERATED_NOT_PARSED,
               role=FileRole.GENERATED.value)
    assert not save_would_publish(incoming, row)


@pytest.mark.parametrize("build", [_github, _gitlab], ids=["github", "gitlab"])
def test_a_new_revision_is_reindexed_whatever_the_role(build) -> None:
    incoming = build("api/client.ts", marked=True, generated_ok=True)
    row = dataclasses.replace(_row(incoming, status=ProgressStatus.COMPLETED.value, reason=GENERATED_SYMBOLS_ONLY,
                                   role=FileRole.GENERATED.value), sha="old", revision="old")
    assert save_would_publish(incoming, row)


@pytest.mark.parametrize("build", [_github, _gitlab], ids=["github", "gitlab"])
def test_mark_removed_with_no_stored_role_keeps_the_outcome(build) -> None:
    """No codeFiles row (None) is not "generated": no re-index on a guess (would loop for a header file)."""
    incoming = build("api/client.ts", marked=False, generated_ok=True)
    row = _row(incoming, status=ProgressStatus.COMPLETED.value, reason=GENERATED_SYMBOLS_ONLY, role=None)
    assert not save_would_publish(incoming, row)


def test_the_private_field_defaults_to_none_on_every_code_record() -> None:
    from app.models.entities import CodeFileRecord

    assert CodeFileRecord.__private_attributes__["_generated_ok"].default is None



# the GitLab root-.gitattributes selection (git diff delete, Compare rename away, a failed stamp write).
def _gitlab_sync():  # noqa: ANN202
    from unittest.mock import AsyncMock

    from app.connectors.sources.gitlab.repos import ReposSync
    from tests.unit.connectors.sources.test_gitlab.conftest import make_mock_connector

    c = make_mock_connector()
    c.record_sync_point.update_sync_point = AsyncMock()
    sync = ReposSync(c)
    sync._content_step = AsyncMock()
    sync._upsert_code_files_by_paths = AsyncMock(return_value=True)
    sync._delete_code_files_by_paths = AsyncMock(return_value=True)
    return c, sync


def _walk_stamp_cleared(c) -> bool:
    from app.connectors.sources.gitlab.code_scheme import (
        FIELD_WALKED_RULES,
        code_scheme_key,
    )

    return any(call.args[0] == code_scheme_key(10) and call.args[1].get(FIELD_WALKED_RULES) == ""
               for call in c.record_sync_point.update_sync_point.await_args_list)


class _Session:
    head_sha = "new"

    def __init__(self, entries) -> None:
        self._entries = entries

    def has_commit(self, sha: str) -> bool:
        return True

    async def diff(self, from_sha: str, to_sha: str):  # noqa: ANN202
        for e in self._entries:
            yield e


@pytest.mark.asyncio
async def test_gitlab_git_a_deleted_root_gitattributes_clears_the_walk_stamp() -> None:
    from app.connectors.sources.github_teams.git_source import DiffEntry

    c, sync = _gitlab_sync()
    await sync._sync_repo_incremental_git(
        _Session([DiffEntry(b"D", 0o100644, 0, "1" * 40, "0" * 40, b".gitattributes")]), 10, "ns/p", "old", "new",
    )
    assert _walk_stamp_cleared(c)


@pytest.mark.asyncio
async def test_gitlab_api_a_root_gitattributes_renamed_away_clears_the_walk_stamp() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    c, sync = _gitlab_sync()
    diffs = [{"old_path": ".gitattributes", "new_path": "docs/.gitattributes", "renamed_file": True, "new_file": False,
              "deleted_file": False, "diff": ""}]
    c.runtime.ds_call = AsyncMock(return_value=SimpleNamespace(success=True, data={"diffs": diffs}, error=None))
    await sync._sync_repo_incremental(10, "ns/p", "old", "new")
    assert _walk_stamp_cleared(c)


@pytest.mark.asyncio
async def test_gitlab_a_failed_walk_stamp_clear_raises_so_the_run_falls_back() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    c, sync = _gitlab_sync()
    c.record_sync_point.update_sync_point = AsyncMock(side_effect=RuntimeError("kv down"))
    diffs = [{"old_path": ".gitattributes", "new_path": ".gitattributes"}]
    c.runtime.ds_call = AsyncMock(return_value=SimpleNamespace(success=True, data={"diffs": diffs}, error=None))
    with pytest.raises(RuntimeError):
        await sync._sync_repo_incremental(10, "ns/p", "old", "new")


def _walk_stamp_written(c) -> bool:
    from app.connectors.sources.gitlab.code_scheme import (
        FIELD_WALKED_RULES,
        code_scheme_key,
    )

    return any(call.args[0] == code_scheme_key(10) and call.args[1].get(FIELD_WALKED_RULES)
               for call in c.record_sync_point.update_sync_point.await_args_list)


@pytest.mark.asyncio
async def test_gitlab_a_walk_under_unread_root_rules_leaves_the_next_run_to_walk() -> None:
    """A walk whose root rules could not be read does not stamp ``walkedRules``; it clears it before the checkpoint."""
    c, sync = _gitlab_sync()
    sync._rules_stale.add(10)
    sync._rules_known = False
    await sync._update_code_repo_checkpoint(10, "new", "ns/p", "main")
    assert _walk_stamp_cleared(c)
    assert not _walk_stamp_written(c)
    first = c.record_sync_point.update_sync_point.await_args_list[0]
    from app.connectors.sources.gitlab.code_scheme import code_scheme_key

    assert first.args[0] == code_scheme_key(10), "cleared before the checkpoint advances"


@pytest.mark.asyncio
async def test_gitlab_an_incremental_run_under_unread_root_rules_leaves_the_next_run_to_walk() -> None:
    """A file first created under unread rules has no role: the next run walks, under readable rules, and gives it one."""
    c, sync = _gitlab_sync()
    sync._rules_known = False
    await sync._update_code_repo_checkpoint(10, "new", "ns/p", "main")
    assert _walk_stamp_cleared(c)


@pytest.mark.asyncio
async def test_gitlab_a_walk_under_read_root_rules_stamps_it() -> None:
    c, sync = _gitlab_sync()
    sync._rules_stale.add(10)
    await sync._update_code_repo_checkpoint(10, "new", "ns/p", "main")
    assert _walk_stamp_written(c)
    assert not _walk_stamp_cleared(c)
