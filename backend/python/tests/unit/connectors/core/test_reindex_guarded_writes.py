"""A re-index writes what it read from the source a while ago, so a processor save it can reach goes through
``_sync_transaction`` or ``_delete_transaction``, which refuse it once a sync has run. A method that writes in a plain
``data_store_provider.transaction()`` must be listed here with why that is right for it."""

from __future__ import annotations

import ast
import asyncio
import inspect
import re
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from dropbox.files import FileMetadata

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
    ReindexSuperseded,
    members_with_grants,
    removals_refused_after_a_sync,
)
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.connectors.sources.dropbox.deletes import apply_out_of_scope_entry
from app.connectors.sources.dropbox.paths import repath_descendants
from app.connectors.sources.google.drive.team import connector as drive_module
from app.connectors.sources.google.drive.team.connector import GoogleDriveTeamConnector
from app.connectors.sources.linear.connector import LinearConnector
from app.models.entities import RecordType
from app.models.permission import EntityType, Permission, PermissionType

if TYPE_CHECKING:
    from collections.abc import Iterator

_READ_PREFIXES = ("get_", "find_", "list_", "count_", "has_", "is_", "check_")

# Why a plain transaction is right. A method that deletes a record, or moves one under another parent, never is.
GRANT = "takes a grant or a membership away: nothing is deleted or moved under a wider parent, and no rule stops applying"
INHERITED_EDGE = "removes inherited edges only: the record keeps its own grants and its parent, so its ancestors are still checked"
SYNC_ONLY = "no re-index reaches it: only a sync, an event of the source or a maintenance run calls it"
ADDRESS = "moves the address's link to the account the source showed with it last, by the time it was shown: what was read earlier does not win"
NO_CALLER = "no connector calls it"
NOT_ACCESS = "changes no record's readers"
READS = "writes nothing; a helper it hands the transaction to only reads"
ADMIN = "writes what an administrator set, not what a re-index read from the source"
LICENCE = "puts the connector's stored model in line with the limit it has now, not with what a re-index read from the source"
BLOCKS = "writes only the type and preview flag of a live record of its organization, which holds whatever ran since the read"

ALLOWED: dict[str, str] = {
    "_write_access_limit": ADMIN,
    "_access_limit_refreshed": ADMIN,
    # a custom source's start-up check and the restore command
    "close_until_checked": SYNC_ONLY,
    "reopen_after_check": SYNC_ONLY,
    "close_for_resync": SYNC_ONLY,
    "reopen_after_resync": SYNC_ONLY,
    "set_model_under_limit": LICENCE,
    "mark_records_as_blocks": BLOCKS,
    "_mark_queued_after_publish": NOT_ACCESS,
    "mark_commenters_backfilled": NOT_ACCESS,
    "mark_partial": NOT_ACCESS,
    "finish_full_sync_memberships": SYNC_ONLY,
    "migrate_group_permissions_to_user": SYNC_ONLY,
    "withdraw_app_user_access": GRANT,
    "reap_external_app_users": GRANT,
    "on_user_group_member_removed": GRANT,
    "remove_user_grants_from_records": SYNC_ONLY,
    "remove_grants_from_records": SYNC_ONLY,
    "remove_principal_grant": GRANT,
    "remove_open_access_from_record_group": GRANT,
    "remove_grants_on_records_owned_by": GRANT,
    "withdraw_team_app_edge": GRANT,
    "remove_user_access_to_connector": GRANT,
    "remove_user_node_access_to_connector": GRANT,
    "remove_user_grants": GRANT,
    "withdraw_user_from_connector": GRANT,
    "remove_user_access_to_record": GRANT,
    "unlink_shared_records_except": GRANT,
    "unlink_authenticator": GRANT,
    "stop_inheriting_permissions": INHERITED_EDGE,
    "delete_edges_between_collections": INHERITED_EDGE,
    "_detach_live_children": SYNC_ONLY,
    "on_records_attached_to_parent": SYNC_ONLY,
    "_link_people": SYNC_ONLY,
    "link_authenticator_to_source_user": SYNC_ONLY,
    "_hand_over_address": ADDRESS,
    "batch_upsert_user_groups": SYNC_ONLY,
    "upsert_permission_edge": SYNC_ONLY,
    "on_user_group_member_added": SYNC_ONLY,
    "migrate_group_to_user_by_external_id": SYNC_ONLY,
    "link_shared_records": SYNC_ONLY,
    "resume_inheriting_permissions": SYNC_ONLY,
    # Drive: _forget_place_the_reporter_contradicts and _place_is_settled_without_the_reporter, both only below run_sync.
    "forget_record_place": SYNC_ONLY,
    # Notion: _prepare_per_user_workspace, only below run_sync.
    "hide_placeholder": SYNC_ONLY,
    "ensure_team_app_edge": SYNC_ONLY,
    "on_record_group_deleted": SYNC_ONLY,
    "delete_unseen_record_groups": SYNC_ONLY,
    "on_user_group_deleted": SYNC_ONLY,
    "delete_user_group_by_id": SYNC_ONLY,
    "on_app_role_deleted": SYNC_ONLY,
    "delete_parent_child_edge_to_record": NO_CALLER,
    "update_record_group_name": NOT_ACCESS,
    "update_user_group_name": NOT_ACCESS,
    "drop_indexed_copies": NOT_ACCESS,
    "queue_waiting_records": NOT_ACCESS,
    "owe_full_sync": NOT_ACCESS,
    "mark_app_messages_skipped": NOT_ACCESS,
    "lower_app_messages_skipped_from": NOT_ACCESS,
    "on_pr_file_changes": NOT_ACCESS,
    "create_record_relation": NOT_ACCESS,
    "holds_source_account": READS,
    "get_linked_source_user_id": READS,
    "get_app_authenticator_user": READS,
    "get_records_owned_by": READS,
}


_STORE = ("self.data_store_provider", "graph_provider", "provider")
# Calls on the store that are neither a read nor a write of it.
_NEITHER = ("transaction", "is_transient_error", "is_transaction_timeout")


def _reads(name: str) -> bool:
    return name.lstrip("_").startswith(_READ_PREFIXES)


def _writes(node: ast.AsyncWith, bound: list[str]) -> bool:
    """A call inside the block on the transaction it bound (``as ...``), or one handed it, that is not a read."""
    def of_the_transaction(expression: ast.expr) -> bool:
        return ast.unparse(expression).split(".")[0] in bound

    for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
        name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
        on_it = isinstance(call.func, ast.Attribute) and of_the_transaction(call.func.value)
        handed_it = any(of_the_transaction(a) for a in (*call.args, *(k.value for k in call.keywords)))
        if (on_it or handed_it) and not _reads(name):
            return True
    return False


def _writes_without_a_block(method: ast.AsyncFunctionDef) -> bool:
    """A write made straight on the store, or through ``execute_in_transaction``."""
    for call in (n for n in ast.walk(method) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
        owner, name = ast.unparse(call.func.value), call.func.attr
        if name == "execute_in_transaction":
            return True
        on_the_store = owner in _STORE or owner.endswith(".graph_provider")
        if on_the_store and name not in _NEITHER and not _reads(name):
            return True
    return False


def _plain_writers() -> set[str]:
    tree = ast.parse(inspect.getsource(inspect.getmodule(DataSourceEntitiesProcessor)))
    processor = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == DataSourceEntitiesProcessor.__name__)
    found = set()
    for method in processor.body:
        if not isinstance(method, ast.AsyncFunctionDef) or method.name in ("_sync_transaction", "_delete_transaction"):
            continue
        if _writes_without_a_block(method):
            found.add(method.name)
        for node in (n for n in ast.walk(method) if isinstance(n, ast.AsyncWith)):
            plain = [i for i in node.items if "data_store_provider.transaction(" in ast.unparse(i.context_expr)]
            if plain and _writes(node, [ast.unparse(i.optional_vars) for i in plain if i.optional_vars]):
                found.add(method.name)
    return found


def test_every_plain_write_of_the_processor_is_listed_with_its_reason() -> None:
    found = _plain_writers()
    assert not found - ALLOWED.keys(), (
        f"{sorted(found - ALLOWED.keys())} write in a plain transaction: use _sync_transaction, or list the reason here")
    assert not ALLOWED.keys() - found, f"{sorted(ALLOWED.keys() - found)} no longer write in a plain transaction"


def test_the_saves_a_reindex_reaches_are_not_listed() -> None:
    guarded = {"batch_upsert_records", "add_permission_to_record", "on_records_detached_from_parent", "on_external_app_users",
               "on_records_deleted_cascade", "delete_records_and_relations", "replace_record_grants",
               "delete_permission_from_record", "delete_group_permission_from_record", "delete_principal_permission_from_record",
               "drop_withdrawn_grants"}  # these four where the connector asks for it: `_removal_transaction`
    assert not guarded & ALLOWED.keys()
    assert not guarded & _plain_writers()


@pytest.mark.asyncio
async def test_a_refusal_is_not_read_as_a_record_the_source_could_not_answer_for() -> None:
    """Connectors skip a record whose check fails; a refused save must reach the event service, which queues it again."""
    refused = AsyncMock(side_effect=ReindexSuperseded("a sync ran"))
    record = MagicMock(record_type=RecordType.TICKET)

    linear = LinearConnector.__new__(LinearConnector)
    linear.logger, linear._check_and_fetch_updated_issue = MagicMock(), refused
    with pytest.raises(ReindexSuperseded):
        await linear._check_and_fetch_updated_record(record)

    linear.data_source, linear.connector_id, linear.config_service = MagicMock(), "c", MagicMock()
    linear._get_fresh_datasource, linear._check_and_fetch_updated_record = AsyncMock(), refused
    with pytest.raises(ReindexSuperseded):
        await linear.reindex_records([record])


@pytest.mark.asyncio
async def test_a_refused_app_membership_is_not_logged_and_dropped() -> None:
    processor = MagicMock(on_external_app_users=AsyncMock(side_effect=ReindexSuperseded("a sync ran")))

    drive = GoogleDriveTeamConnector.__new__(GoogleDriveTeamConnector)
    drive.logger, drive.data_entities_processor, drive.connector_id, drive._listing_cut = MagicMock(), processor, "c", False
    with pytest.raises(ReindexSuperseded):
        await drive._flush_external_app_users({"outsider@other.test"})


@pytest.mark.asyncio
async def test_a_grant_to_a_person_outside_writes_their_membership_in_the_same_transaction() -> None:
    processor = DataSourceEntitiesProcessor.__new__(DataSourceEntitiesProcessor)
    processor.logger, processor.org_id = MagicMock(), "org"
    processor._account_principal = AsyncMock(return_value=None)
    processor._resolve_principal = AsyncMock(side_effect=lambda email, *_, **__: (email.split("@")[0], "people"))
    tx_store = MagicMock(ensure_app_membership=AsyncMock())
    record = MagicMock(id="r", connector_id="c")
    grants = [Permission(email=e, type=PermissionType.READ, entity_type=EntityType.USER)
              for e in ("outsider@other.test", "alice@example.com")]

    await processor._record_permission_edges(record, grants, tx_store)
    tx_store.ensure_app_membership.assert_not_awaited()  # a sync gives membership at its end

    with members_with_grants(lambda email: email.endswith("@other.test")):
        await processor._record_permission_edges(record, grants, tx_store)
    tx_store.ensure_app_membership.assert_awaited_once_with("outsider", "people", "c", is_external=True)


def test_no_caller_holds_a_transaction_when_it_enters_the_grant_fence() -> None:
    """A guarded save waits at the grant fence for an admission removing an old account's grants. A caller already inside
    a transaction could hold what that removal needs, and both would wait for ever."""
    fenced = {"batch_upsert_records", "add_permission_to_record", "on_records_detached_from_parent", "on_external_app_users"}
    app = Path(inspect.getfile(DataSourceEntitiesProcessor)).parents[4]
    calls, inside = 0, []
    for path in app.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if not any(name in source for name in fenced):
            continue

        def walk(node: ast.AST, in_transaction: bool, where: Path = path) -> None:
            nonlocal calls
            if isinstance(node, ast.AsyncWith):
                in_transaction = in_transaction or any(
                    "transaction(" in ast.unparse(i.context_expr) for i in node.items)
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in fenced
                    and "processor" in ast.unparse(node.func.value)):
                calls += 1
                if in_transaction:
                    inside.append(f"{where.name}:{node.lineno}")
            for child in ast.iter_child_nodes(node):
                walk(child, in_transaction)

        walk(ast.parse(source), False)
    assert calls, "no caller found: the scan looks for the wrong names"
    assert not inside


@pytest.mark.asyncio
async def test_a_refused_delete_of_a_left_out_file_ends_the_dropbox_reindex_and_marks_no_run_failed() -> None:
    """The connector's health is shared with a sync running on the same object: a refusal is not its failure."""
    dropbox = DropboxConnector.__new__(DropboxConnector)
    record = MagicMock(id="r1", external_record_id="id:1", external_record_group_id="g")
    processor = MagicMock(
        org_id="o", get_record_by_external_id=AsyncMock(return_value=record),
        on_records_deleted_cascade=AsyncMock(side_effect=ReindexSuperseded("a sync ran")),
        reindex_existing_records=AsyncMock())
    dropbox.logger, dropbox.data_entities_processor, dropbox.connector_id = MagicMock(), processor, "c"
    dropbox.data_source, dropbox._health = MagicMock(), MagicMock()

    async def left_out(_org: str, _record: object) -> None:
        await apply_out_of_scope_entry(processor, "c", "id:1", dropbox.logger)

    async def check(_org: str, _record: object) -> None:
        entry = MagicMock(spec=FileMetadata, id="id:1", path_lower="/a.tmp", path_display="/a.tmp")
        entry.name = "a.tmp"
        dropbox._pass_extension_filter = MagicMock(return_value=False)
        dropbox._pass_date_filters = MagicMock(return_value=True)
        await dropbox._process_dropbox_entry(entry, "u", "u@example.com", "g", False)

    for how in (left_out, check):
        dropbox._check_and_fetch_updated_record = how
        with pytest.raises(ReindexSuperseded):
            await dropbox.reindex_records([record])

    processor.reindex_existing_records.assert_not_awaited()
    dropbox._health.skipped.assert_not_called()


@pytest.mark.asyncio
async def test_a_refused_path_rewrite_is_not_logged_and_dropped() -> None:
    processor = MagicMock(get_records_by_parent=AsyncMock(side_effect=ReindexSuperseded("a sync ran")))
    with pytest.raises(ReindexSuperseded):
        await repath_descendants(processor, "c", "folder", "/old", "/new", MagicMock())


@pytest.mark.asyncio
async def test_a_refused_linear_removal_ends_the_issue_check() -> None:
    """The issue moved to a team left out: removing it is refused, and the refusal leaves the issue check."""
    linear = LinearConnector.__new__(LinearConnector)
    linear.logger, linear.connector_id, linear.sync_filters = MagicMock(), "c", None
    issue = {"id": "i1", "team": {"id": "elsewhere"}, "updatedAt": "2026-01-02T00:00:00.000Z"}
    linear._get_fresh_datasource = AsyncMock(return_value=MagicMock(
        issue=AsyncMock(return_value=MagicMock(success=True, data={"issue": issue}))))
    linear.data_entities_processor = MagicMock(get_record_group_by_external_id=AsyncMock(return_value=None))
    linear._remover = MagicMock(remove_record=AsyncMock(side_effect=ReindexSuperseded("a sync ran")))
    record = MagicMock(external_record_id="i1", external_record_group_id="team", source_updated_at=1)

    with pytest.raises(ReindexSuperseded):
        await linear._check_and_fetch_updated_issue(record)


@pytest.mark.asyncio
async def test_every_drive_reindex_handler_lets_a_refusal_through(monkeypatch: pytest.MonkeyPatch) -> None:
    refused = AsyncMock(side_effect=ReindexSuperseded("a sync ran"))

    loop = GoogleDriveTeamConnector.__new__(GoogleDriveTeamConnector)
    loop.logger, loop.connector_id, loop.drive_data_source = MagicMock(), "c", MagicMock()
    loop.data_entities_processor = MagicMock(org_id="o", skips_permission_writes=AsyncMock(return_value=False))
    loop._check_and_fetch_updated_record, loop._listing_cut = refused, False
    loop._sync_notes = drive_module._ItemNotes()
    with pytest.raises(ReindexSuperseded):
        await loop.reindex_records([MagicMock()])

    check = GoogleDriveTeamConnector.__new__(GoogleDriveTeamConnector)
    check.logger, check.data_entities_processor, check.synced_user_emails = MagicMock(), MagicMock(), set()
    monkeypatch.setattr(drive_module, "get_impersonation_candidates", refused)
    with pytest.raises(ReindexSuperseded):
        await check._check_and_fetch_updated_record("o", MagicMock())

    item = GoogleDriveTeamConnector.__new__(GoogleDriveTeamConnector)
    item.logger, item.connector_id, item._sync_ledger = MagicMock(), "c", MagicMock()
    item.data_entities_processor = MagicMock(get_record_by_external_id=refused)
    item._pass_date_filters = item._pass_extension_filter = MagicMock(return_value=True)
    with pytest.raises(ReindexSuperseded):
        await item._process_drive_item(
            {"id": "f", "name": "f"}, "u", "u@example.com", "d", bypass_folder_filter=True, raise_on_failure=True)
    item._sync_ledger.fail_item.assert_not_called()


def _removes_under_the_stamp() -> bool:
    """Whether the processor would refuse a single removal made here once a sync has run."""
    processor = MagicMock()
    DataSourceEntitiesProcessor._removal_transaction(processor)
    return processor._delete_transaction.called


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["well", "refused", "with an error"])
async def test_only_a_drive_workspace_reindex_has_its_single_removals_refused(ends: str) -> None:
    """Not the sync beside it on the same connector, not another connector's re-index, and nothing after it ended."""
    drive = GoogleDriveTeamConnector.__new__(GoogleDriveTeamConnector)
    drive.logger, drive.connector_id, drive.drive_data_source, drive._listing_cut = MagicMock(), "c", MagicMock(), False
    drive.data_entities_processor = MagicMock(
        org_id="o", skips_permission_writes=AsyncMock(return_value=False), reindex_existing_records=AsyncMock())
    drive._sync_notes, drive._owe_check_of_refused_write = drive_module._ItemNotes(), AsyncMock()
    if ends == "with an error":
        drive.data_entities_processor.reindex_existing_records.side_effect = RuntimeError("the queue is down")
    during, reading, go = [], asyncio.Event(), asyncio.Event()

    async def read(*_a: object) -> None:
        reading.set()
        await go.wait()
        during.append(_removes_under_the_stamp())
        if ends == "refused":
            raise ReindexSuperseded("a sync ran")

    drive._check_and_fetch_updated_record = read

    async def beside() -> None:
        await reading.wait()
        during.append(_removes_under_the_stamp())
        go.set()

    async def reindex() -> None:
        for _ in range(2):
            try:
                await drive.reindex_records([MagicMock()])
            except (ReindexSuperseded, RuntimeError):
                assert ends != "well"
            during.append(_removes_under_the_stamp())

    await asyncio.gather(reindex(), beside())
    assert during == [False, True, False, True, False]
    assert removals_refused_after_a_sync.get() is False


# Handlers that record a failure in state a running sync on the same connector object reads.
_SHARED_FAILURE = re.compile(r"_health\b|_sync_ledger|fail_item|_stats\.|note_incomplete|\._failed|\.failed\b|hold_checkpoint")


def test_no_reindex_path_records_a_refused_write_as_a_failure_of_the_sync() -> None:
    """In connector code a re-index reaches, an ``except Exception`` around a guarded save that notes a failure in shared
    state comes after ``except ReindexSuperseded``."""
    app = Path(inspect.getfile(DataSourceEntitiesProcessor)).parents[4]
    tree = ast.parse(inspect.getsource(inspect.getmodule(DataSourceEntitiesProcessor)))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == DataSourceEntitiesProcessor.__name__)
    methods = {m.name: ast.unparse(m) for m in cls.body if isinstance(m, ast.AsyncFunctionDef)}
    guarded = {n for n, src in methods.items() if re.search(r"self\._(sync|delete)_transaction\(", src)}
    for _ in range(3):  # and the methods that call one of those
        guarded |= {n for n, src in methods.items() if any(f"self.{g}(" in src for g in guarded)}
    functions: dict[str, list] = {}
    for path in [*(app / "connectors/sources").rglob("*.py"), *(app / "ee").rglob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                functions.setdefault(node.name, []).append((path, node))

    def called(path: Path, node: ast.AST) -> Iterator[tuple[str, str, list]]:
        for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
            name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
            source, near = ast.unparse(call.func), []
            if isinstance(call.func, ast.Name) or source.startswith(("self.", "super()")):
                found = functions.get(name, [])
                near = [f for f in found if f[0] == path] or [
                    f for f in found if f[0].parent == path.parent or "ee" in f[0].parts]
            yield name, source, near

    def saves(path: Path, node: ast.AST, seen: set[int]) -> bool:
        for name, source, near in called(path, node):
            if name in guarded and "processor" in source:
                return True
            for other, function in near:
                if id(function) not in seen:
                    seen.add(id(function))
                    if saves(other, function, seen):
                        return True
        return False

    reached: dict[int, tuple] = {}
    todo = list(functions["reindex_records"])
    while todo:
        path, node = todo.pop()
        if id(node) not in reached:
            reached[id(node)] = (path, node)
            todo += [f for _, _, near in called(path, node) for f in near]

    offenders = []
    for path, function in reached.values():
        for node in (n for n in ast.walk(function) if isinstance(n, ast.Try)):
            if not saves(path, ast.Module(body=node.body, type_ignores=[]), set()):
                continue
            for handler in node.handlers:
                caught = ast.unparse(handler.type) if handler.type else ""
                if "ReindexSuperseded" in caught:
                    break
                if caught in ("", "Exception", "BaseException") and _SHARED_FAILURE.search(
                        "\n".join(ast.unparse(s) for s in handler.body)):
                    offenders.append(f"{path.relative_to(app)}:{handler.lineno} {function.name}")
    assert not offenders


def test_the_processors_conditional_provider_writes_carry_no_scope_field() -> None:
    """``test_structural_writers`` allows ``update_nodes_if`` for the whole processor file on the ground that it writes no
    field a vector point's scope or an access answer is made of. That holds for the calls listed here: another one, or
    another field in one of them, has to be judged again."""
    allowed = {"mark_records_as_blocks": ["'mimeType'", "'previewRenderable'"], "set_content_states": ["CONTENT_STATE_PROPERTY"]}
    tree = ast.parse(inspect.getsource(inspect.getmodule(DataSourceEntitiesProcessor)))
    found = {}
    for function in (n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)):
        assigned = {
            t.id: n.value for n in ast.walk(function) if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)
        }
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "update_nodes_if":
                updates = node.args[1]
                if isinstance(updates, ast.Name):
                    updates = assigned[updates.id]
                assert function.name not in found and isinstance(updates, ast.DictComp) and isinstance(updates.value, ast.Dict)
                found[function.name] = [ast.unparse(key) for key in updates.value.keys]
                if function.name == "mark_records_as_blocks":
                    assert ast.unparse(updates.value.values[0]) == "MimeTypes.BLOCKS.value"
    assert "mark_records_as_blocks" in found
    assert found == {name: allowed.get(name) for name in found}
