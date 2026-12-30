"""CG40 plan review: tests the plan's own test list does not pin (transactional save path, read counts, failure modes)."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.content_cache.repo_index import RepoIndex
from app.connectors.core.base.content_cache.types import Decision, KeptEntry, StoredRow
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    save_would_publish,
)
from app.models.entities import CodeFileRecord, OriginTypes, Record, RecordType
from app.modules.parsers.code_parser.file_role import FileRole
from app.utils.user_errors import GENERATED_SYMBOLS_ONLY
from tests.unit.connectors.core.test_data_processor import (
    _make_processor,
    _make_tx_store,
)


def _code(path: str, *, role: FileRole, generated_ok: bool | None, rev: str = "blob-1") -> CodeFileRecord:
    r = CodeFileRecord(
        org_id="org-1", record_name=path.rsplit("/", 1)[-1], record_type=RecordType.CODE_FILE.value,
        external_record_id=f"/1/blob/{path}", version=0, origin=OriginTypes.CONNECTOR.value, connector_name="GITHUB",
        connector_id="conn-1", mime_type="text/typescript", external_revision_id=rev, file_path=path, file_hash=rev,
        file_role=role.value, extension="ts", language="typescript",
    )
    r._generated_ok = generated_ok
    return r


def _stored(incoming: Record, *, symbols_only: bool, rev: str = "blob-1") -> Record:
    return Record(
        id=f"id-{incoming.external_record_id}", org_id="org-1", record_name=incoming.record_name,
        record_type=incoming.record_type, external_record_id=incoming.external_record_id, external_revision_id=rev,
        version=0, origin=incoming.origin, connector_name=incoming.connector_name, connector_id=incoming.connector_id,
        mime_type=incoming.mime_type, indexing_status=ProgressStatus.COMPLETED.value,
        reason=GENERATED_SYMBOLS_ONLY if symbols_only else None,
    )


def _proc(tx_store):  # noqa: ANN202
    proc = _make_processor()
    t = AsyncMock()
    t.__aenter__ = AsyncMock(return_value=tx_store)
    t.__aexit__ = AsyncMock(return_value=False)
    proc.data_store_provider.transaction.return_value = t
    return proc


def _upserted(tx_store) -> list:
    return [r for call in tx_store.batch_upsert_records.await_args_list for r in call.args[0]]


async def _save(incoming: CodeFileRecord, stored: Record, stored_role: str | None):  # noqa: ANN202
    tx = _make_tx_store()
    tx.get_record_by_external_id.return_value = stored
    tx.get_code_file_role = AsyncMock(return_value=stored_role)
    proc = _proc(tx)
    await proc.on_new_records([(incoming, [])])
    return tx, proc


# --- transactional save (GitHub REST walk, every GitLab walk) ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_mark_removed_reindexes_through_the_transactional_save_with_one_role_read() -> None:
    inc = _code("api/client.ts", role=FileRole.SOURCE, generated_ok=True)
    tx, proc = await _save(inc, _stored(inc, symbols_only=True), FileRole.GENERATED.value)
    saved = _upserted(tx)[0]
    assert saved.indexing_status == ProgressStatus.NOT_STARTED.value
    assert saved.reason is None, "the symbols-only reason must not survive a re-index to full (else R2/R3 loop)"
    tx.get_code_file_role.assert_awaited_once()
    proc.messaging_producer.send_messages.assert_awaited()


@pytest.mark.asyncio
async def test_a_header_detected_symbols_only_file_is_kept_but_pays_one_role_read_per_save() -> None:
    inc = _code("api/client.ts", role=FileRole.SOURCE, generated_ok=True)
    tx, proc = await _save(inc, _stored(inc, symbols_only=True), FileRole.SOURCE.value)
    saved = _upserted(tx)[0]
    assert saved.indexing_status == ProgressStatus.COMPLETED.value and saved.reason == GENERATED_SYMBOLS_ONLY
    # The plan's "steady state: zero extra reads" does not hold: every unchanged save of a header file reads the role.
    assert tx.get_code_file_role.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["other-connector", "new-revision", "stored-full"])
async def test_no_role_read_outside_r3_candidates(case: str) -> None:
    inc = _code("api/client.ts", role=FileRole.SOURCE, generated_ok=None if case == "other-connector" else True)
    stored = _stored(inc, symbols_only=case != "stored-full", rev="blob-0" if case == "new-revision" else "blob-1")
    tx, _ = await _save(inc, stored, FileRole.GENERATED.value)
    tx.get_code_file_role.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_role_read_never_keeps_the_stored_outcome_silently() -> None:
    inc = _code("api/client.ts", role=FileRole.SOURCE, generated_ok=True)
    tx = _make_tx_store()
    tx.get_record_by_external_id.return_value = _stored(inc, symbols_only=True)
    tx.get_code_file_role = AsyncMock(side_effect=RuntimeError("graph down"))
    proc = _proc(tx)
    try:
        ok = await proc.on_new_records([(inc, [])])
    except RuntimeError:
        ok = False
    assert ok is False or not _upserted(tx), "an outage was read as 'role unchanged' and the batch reported success"


@pytest.mark.asyncio
async def test_switch_off_clears_the_symbols_only_reason() -> None:
    inc = _code("api/client.ts", role=FileRole.SOURCE, generated_ok=False)
    tx, _ = await _save(inc, _stored(inc, symbols_only=True), None)
    saved = _upserted(tx)[0]
    assert saved.indexing_status == ProgressStatus.NOT_STARTED.value and saved.reason is None
    tx.get_code_file_role.assert_not_awaited()


@pytest.mark.asyncio
async def test_r1_mark_added_reindexes_and_is_settled_after_symbols_only() -> None:
    inc = _code("api/client.ts", role=FileRole.GENERATED, generated_ok=True)
    tx, _ = await _save(inc, _stored(inc, symbols_only=False), None)
    assert _upserted(tx)[0].indexing_status == ProgressStatus.NOT_STARTED.value
    tx2, _ = await _save(inc, _stored(inc, symbols_only=True), None)
    assert _upserted(tx2)[0].indexing_status == ProgressStatus.COMPLETED.value, "no loop once symbols-only"


@pytest.mark.asyncio
async def test_a_refused_generated_file_is_not_requeued_every_sync() -> None:
    inc = _code("api/client.json", role=FileRole.GENERATED, generated_ok=True)
    stored = _stored(inc, symbols_only=False)
    stored.indexing_status = ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    tx, _ = await _save(inc, stored, None)
    assert _upserted(tx)[0].indexing_status == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value


# --- classifier (GitHub git walk) ------------------------------------------------------------------------------------------

def _row(inc: Record, *, symbols_only: bool, role: str | None) -> StoredRow:
    return StoredRow(
        record_id="r", path=inc.file_path.encode(), sha=inc.external_revision_id, status=ProgressStatus.COMPLETED.value,
        placeholder=False, trashed=False, delete_source=None, origin=OriginTypes.CONNECTOR.value,
        revision=inc.external_revision_id, mime=inc.mime_type, name=inc.record_name,
        reason=GENERATED_SYMBOLS_ONLY if symbols_only else None, role=role,
    )


def test_repo_index_role_round_trip_and_one_hold_for_one_flipped_role(tmp_path) -> None:
    d = tmp_path / "idx"
    d.mkdir(mode=0o700)
    index = RepoIndex(d / "i.sqlite")
    flipped = _code("a/flipped.ts", role=FileRole.SOURCE, generated_ok=True)
    header = _code("a/header.ts", role=FileRole.SOURCE, generated_ok=True)
    index.add_kept([KeptEntry(b"a/flipped.ts", "blob-1", 0o100644), KeptEntry(b"a/header.ts", "blob-1", 0o100644)])
    index.add_stored([
        _row(flipped, symbols_only=True, role=FileRole.GENERATED.value),
        _row(header, symbols_only=True, role=FileRole.SOURCE.value),
    ])
    index.mark_complete()
    by_path = {b"a/flipped.ts": flipped, b"a/header.ts": header}
    out = list(index.classify(lambda kept, stored: save_would_publish(by_path[kept.path], stored)))
    decisions = {entry.path: decision for decision, entry in out if decision is not Decision.PRUNE}
    assert decisions.get(b"a/flipped.ts") is Decision.HOLD
    assert decisions.get(b"a/header.ts") is Decision.SKIP_UNCHANGED


def test_stored_row_from_a_typed_record_carries_its_role() -> None:
    rec = _code("x.ts", role=FileRole.GENERATED, generated_ok=None)
    rec.id = "r1"
    assert StoredRow.from_record(rec, b"x.ts").role == FileRole.GENERATED.value
    base = _stored(rec, symbols_only=True)
    assert StoredRow.from_record(base, b"x.ts").role is None


# --- GitLab: a root rules read that fails must not walk (or stamp) ---------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["failed", "absent-first-stamp"])
async def test_gitlab_root_digest_failure_and_missing_stamp_do_not_walk(state: str) -> None:
    from types import SimpleNamespace

    from app.connectors.sources.gitlab.repos import LinguistRead, ReposSync, WalkOutcome
    from tests.unit.connectors.sources.test_gitlab.conftest import (
        branch_res,
        make_mock_connector,
    )

    c = make_mock_connector()
    c.record_sync_point.read_sync_point = AsyncMock(
        return_value={"walkedRoot": "digest-of-the-old-root-rules"} if state == "failed" else {}
    )
    c.runtime.ds_call = AsyncMock(return_value=branch_res("new-sha"))
    sync = ReposSync(c)
    sync._walked_rules_current = AsyncMock(return_value=True)
    sync._walked_nested_current = AsyncMock(return_value=True)
    sync._get_code_repo_checkpoint = AsyncMock(return_value=("old-sha", "ns/project", "main"))
    sync._get_code_sync_point = AsyncMock(return_value={"idScheme": "x"})
    sync._stored_code_has_encoded_ids = AsyncMock(return_value=False)
    sync._stamp_code_id_scheme = AsyncMock()
    sync._open_git = AsyncMock(return_value=SimpleNamespace(cause="git_off", lasting=False))
    sync._load_linguist_exclusions = AsyncMock(
        return_value=LinguistRead("failed") if state == "failed" else LinguistRead("absent")
    )
    sync._walk_with_resume = AsyncMock(return_value=(WalkOutcome.COMPLETE, "new-sha"))
    sync._update_code_repo_checkpoint = AsyncMock()
    sync._clean_skipped_folders = AsyncMock()
    sync._sync_repo_incremental = AsyncMock(return_value=True)
    await sync.run(10, "ns/project", "main")
    sync._walk_with_resume.assert_not_awaited()
    sync._sync_repo_incremental.assert_awaited_once()


# --- GitHub: root .gitattributes removed --------------------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(("delta", "settled"), [
    (({".gitattributes": "x"}, {}, {}), False),   # removed (deletes)
    (({}, {}, {"src/a.ts": "s"}), True),          # unrelated
    (({}, {}, {"pkg/.gitattributes_backup": "s"}), True),
])
async def test_github_root_gitattributes_selection(delta, settled: bool) -> None:
    from app.connectors.sources.github_teams.repos import ReposSync
    from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions
    from app.modules.parsers.code_parser.path_policy import PathPolicy
    from tests.unit.connectors.sources.test_github_teams.conftest import (
        make_mock_connector,
        make_repo,
    )

    sync = ReposSync(make_mock_connector())
    sync._root_linguist = parse_linguist_exclusions("")
    sync._policy = PathPolicy(linguist=sync._root_linguist, generated_ok=True)
    sync._nested = {}
    sync.git.delta = AsyncMock(return_value=delta)
    sync._drop_excluded_changes = lambda *changes: ({}, {}, {}, [])
    await sync._incremental_sync(make_repo(repo_id=1), "from", "to")
    assert sync._rules_settled is settled


@pytest.mark.asyncio
async def test_another_connector_keeps_a_symbols_only_record() -> None:
    inc = _code("api/client.ts", role=FileRole.SOURCE, generated_ok=None)
    tx, _ = await _save(inc, _stored(inc, symbols_only=True), None)
    assert _upserted(tx)[0].indexing_status == ProgressStatus.COMPLETED.value
