"""``copy_is_of``: a record is pointed at another record's stored copy only when that copy is of its content."""
from __future__ import annotations

import ast
import base64
import contextvars
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app
from app.exceptions.storage_exceptions import StoredRecordTooLargeError
from app.modules.indexing.connector_off_events import (
    begin_run_revision,
    note_run_checksum,
    run_checksum,
)
from app.modules.indexing.copy_checksum import (
    begin_content_write,
    copy_is_of,
    may_finish_on,
)
from app.modules.indexing.vrid_guard import is_guarded
from app.modules.transformers.blob_storage import (
    DocumentRetiredError,
    StorageDocumentNotFoundError,
)
from app.modules.transformers.sink_orchestrator import SinkOrchestrator
from app.modules.transformers.vectorstore import VirtualRecordBusy

MD5, OTHER = "a" * 32, "b" * 32


@pytest.mark.parametrize(("stored", "md5", "answer"), [
    ({"md5_hash": MD5}, MD5, True),
    ({"md5_hash": OTHER}, MD5, False),
    ({"md5_hash": MD5}, None, False),
    ({"md5_hash": "kAFQmDzST7DWlj99KOF/cg=="}, MD5, False),
    ({"md5_hash": None}, MD5, None),
    ({}, MD5, None),
    (None, MD5, None),
])
async def test_it_goes_by_what_the_copy_names(stored: dict | None, md5: str | None, answer: bool | None) -> None:
    blobs = SimpleNamespace(get_record_from_storage=AsyncMock(return_value=stored))
    assert await copy_is_of(SimpleNamespace(blob_storage=blobs), "org", "vrid", md5) is answer


_B64 = base64.b64encode(bytes.fromhex(MD5)).decode()


@pytest.mark.parametrize(("named", "record", "finishes"), [
    (MD5, {"md5Checksum": MD5}, True),
    (MD5, {"md5Checksum": _B64, "failedAt": 9}, True),  # the same content, whatever the last run did
    (MD5, {"md5Checksum": OTHER}, False),
    (MD5, {"md5Checksum": base64.b64encode(bytes.fromhex(OTHER)).decode()}, False),
    # Not comparable: the last run decides.
    (MD5, {"md5Checksum": OTHER, "mimeType": "text/html"}, True),
    (MD5, {"md5Checksum": OTHER, "mimeType": "application/json"}, True),
    (MD5, {"md5Checksum": OTHER, "recordType": "CONFLUENCE_PAGE", "failedAt": 9}, False),
    (MD5, {"md5Checksum": "an-etag-3"}, True),
    (MD5, {"md5Checksum": None, "failedAt": 9}, False),
    (None, {"md5Checksum": MD5}, True),
    (None, {"md5Checksum": MD5, "failedAt": 3}, True),  # indexed since
    (None, {"md5Checksum": MD5, "failedAt": 9}, False),
    (None, {"md5Checksum": MD5, "failedAt": 9, "lastIndexTimestamp": None}, False),
    # a run began and the file waits for another one with the same content; the same count after that run ended; a rebuild of a finished file
    (None, {"md5Checksum": MD5, "indexingStatus": "QUEUED", "firstQueuedAt": 9, "indexingAttempts": 1}, False),
    (None, {"md5Checksum": MD5, "indexingStatus": "NOT_STARTED", "firstQueuedAt": 9, "indexingAttempts": 1}, False),
    (None, {"md5Checksum": MD5, "indexingStatus": "NOT_STARTED", "firstQueuedAt": 3, "indexingAttempts": 1}, True),
    (None, {"md5Checksum": MD5, "indexingStatus": "NOT_STARTED", "firstQueuedAt": 9, "indexingAttempts": 0}, True),
    (None, {"md5Checksum": MD5, "indexingStatus": "PASSWORD_PROTECTED"}, False),
    (None, {"md5Checksum": MD5, "indexingStatus": "AUTO_INDEX_OFF"}, False),
    (None, {"md5Checksum": MD5, "indexingStatus": "QUEUED", "rebuildClaimToken": "t"}, False),  # the same record, claimed by a rebuild
    (MD5, {"md5Checksum": MD5, "indexingStatus": "QUEUED", "rebuildClaimToken": "t"}, True),
    (None, {"md5Checksum": MD5, "indexingStatus": "ENABLE_MULTIMODAL_MODELS"}, False),
    (None, {"md5Checksum": MD5, "indexingStatus": "FILE_TYPE_NOT_SUPPORTED"}, False),
    (None, {"md5Checksum": MD5, "failedAt": 5}, False),  # the write that ends a run with an error stamps both times
    # No checksum: saved with content that no run has read, unless its revision is the indexed one and says so.
    (MD5, {"md5Checksum": None}, False),
    (None, {"md5Checksum": None}, False),
    (MD5, {"md5Checksum": None, "connectorName": "DRIVE", "externalRevisionId": "r2", "indexedRevisionId": "r1"}, False),
    (MD5, {"md5Checksum": None, "connectorName": "DRIVE", "externalRevisionId": "r2", "indexedRevisionId": "r2"}, True),
    (MD5, {"md5Checksum": None, "connectorName": "DRIVE", "externalRevisionId": "r2", "indexedRevisionId": "r2", "failedAt": 9}, False),
    (MD5, {"md5Checksum": None, "connectorName": "CONFLUENCE", "externalRevisionId": "2", "indexedRevisionId": "2"}, False),  # can change at one revision
    # Another holder: the copy may be of its content.
    (None, {"md5Checksum": MD5, "other": MD5}, True),
    (None, {"md5Checksum": MD5, "other": OTHER}, False),
    (OTHER, {"md5Checksum": MD5, "mimeType": "text/html", "other": OTHER}, False),
    (MD5, {"md5Checksum": MD5, "other": OTHER}, True),
])
async def test_a_rebuild_finishes_a_record_only_on_a_copy_not_shown_to_be_of_other_content(named: str | None, record: dict, finishes: bool) -> None:
    stored = {} if named is None else {"md5_hash": named}
    record = {"mimeType": "application/pdf", "recordType": "FILE", "lastIndexTimestamp": 5, **record}
    others = [{"_key": "r2", "md5Checksum": record.pop("other")}] if "other" in record else []
    graph = SimpleNamespace(get_nodes_by_filters=AsyncMock(return_value=[{"_key": "r1", "md5Checksum": record["md5Checksum"]}, *others]))
    assert await may_finish_on(graph, "vrid", "r1", stored, record) is finishes


async def test_a_copy_that_cannot_be_read_is_no_answer() -> None:
    blobs = SimpleNamespace(get_record_from_storage=AsyncMock(side_effect=ConnectionError("storage")))
    with pytest.raises(ConnectionError):
        await copy_is_of(SimpleNamespace(blob_storage=blobs), "org", "vrid", MD5)


def test_a_copy_names_the_checksum_of_the_bytes_its_run_read() -> None:
    """Not the record's: a sync can have saved the checksum of newer content by then."""
    contextvars.copy_context().run(_named_in_a_run)


def _named_in_a_run() -> None:
    assert run_checksum("r1") is None, "outside a run"
    begin_run_revision({"_key": "r1", "md5Checksum": OTHER})
    assert run_checksum("r1") is None, "a run that takes no checksum: the copy names none"
    note_run_checksum("r1", MD5)
    assert (run_checksum("r1"), run_checksum("r2")) == (MD5, None)


@pytest.mark.parametrize("error", [StoredRecordTooLargeError("too large"), StorageDocumentNotFoundError(), DocumentRetiredError()])
async def test_a_copy_that_can_never_be_read_is_not_shown(error: Exception) -> None:
    blobs = SimpleNamespace(get_record_from_storage=AsyncMock(side_effect=error))
    assert await copy_is_of(SimpleNamespace(blob_storage=blobs), "org", "vrid", MD5) is None


ME = {"_key": "r1", "md5Checksum": OTHER}


@pytest.mark.parametrize(("in_place", "md5", "others", "written"), [
    (True, MD5, [], True),
    (True, MD5, [MD5, MD5], True),
    (True, MD5, [MD5, OTHER], False),
    (True, MD5, [None], False),
    (True, None, [None], False),
    (True, None, [], True),
    (False, MD5, [OTHER], True),  # an id made for this run: nobody is asked
])
async def test_content_is_written_in_place_only_while_all_holders_have_it(in_place: bool, md5: str | None, others: list, written: bool) -> None:
    guarded: list[bool] = []

    async def apply(_ctx: object) -> None:
        guarded.append(is_guarded("org", "vrid"))

    holders = AsyncMock(return_value=[ME, *({"_key": f"other{i}", "md5Checksum": theirs} for i, theirs in enumerate(others))])
    graph = SimpleNamespace(get_nodes_by_filters=holders)
    sink = SinkOrchestrator(AsyncMock(), SimpleNamespace(apply=apply), AsyncMock(), graph, logging.getLogger("test"), AsyncMock())
    ctx = SimpleNamespace(record=SimpleNamespace(id="r1", org_id="org", virtual_record_id="vrid", block_containers=None, md5_hash=None), settings={})
    begin_run_revision(ME)
    note_run_checksum("r1", md5)
    begin_content_write("r1", in_place=in_place)
    if written:
        await sink.write_blob(ctx)
    else:
        with pytest.raises(VirtualRecordBusy):
            await sink.write_blob(ctx)
    assert guarded == ([in_place] if written else [])
    assert holders.await_count == int(in_place)


STORES = {"write_blob", "rewrite_semantic_metadata", "save_reconciliation_metadata"}
# Every function that writes under the id of a stored copy, and what keeps other content from its holders.
STORED_BY = {
    "app/modules/transformers/sink_orchestrator.py:index": "write_blob: holding_for_write",
    "app/modules/transformers/sink_orchestrator.py:_save_reconciliation_metadata": "the block list of the content index has written",
    "app/modules/transformers/sink_orchestrator.py:clear_vectors_and_metadata": "an empty block list, under holding_for_write",
    "app/events/emptied_record.py:drop_previous_vectors_of_emptied_record": "an empty block list, when nobody else holds the id",
    "app/modules/pipeline/stages/record_io.py:_write_section": "the semantic metadata of the stored content, under the lease of its revision",
    "app/modules/indexing/record_label_repair.py:_write_under_lease": "the labels of the stored content, under the record's lease",
}


def test_every_place_that_writes_a_stored_copy_is_known() -> None:
    root, found, applies = Path(app.__file__).parent.parent, set(), set()
    for path in _files(*STORES, "blob_storage"):
        for function in ast.walk(ast.parse(path.read_bytes())):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            calls = [n for n in ast.walk(function) if isinstance(n, ast.Call)]
            place = f"{path.relative_to(root)}:{function.name}"
            if any(_name(call) in STORES for call in calls):
                found.add(place)
            if any(_name(call) == "apply" and "blob_storage" in ast.unparse(call.func) for call in calls):
                applies.add(place)
    assert found == set(STORED_BY), sorted(found ^ set(STORED_BY))
    assert applies == {"app/modules/transformers/sink_orchestrator.py:write_blob"}


WRITES = {
    "update_node", "update_nodes", "update_node_fields_if", "update_node_fields_if_match", "update_record_fields", "batch_update_nodes",
    "batch_upsert_nodes", "update_queued_duplicates_status",
}
ASKS = "asks copy_is_of"
OWN = "the id of the record's own run"
EVENT = "an event or a condition, not a record"
READS = "a filter or a result of a read"
# Every function that writes the id of a stored copy on a record, and why it may.
KNOWN = {
    "app/events/events.py:_reuse_finished_duplicate": ASKS,
    "app/modules/pipeline/duplicates.py:_promote": ASKS,
    "app/modules/transformers/swap_commit.py:_repoint_twins": ASKS,
    "app/modules/transformers/swap_commit.py:one": "called by _repoint_twins only, after it asked",
    "app/events/events.py:_attach_to_finished_twin": "called by _reuse_finished_duplicate only, after it asked",
    "app/services/messaging/kafka/handlers/record.py:_propagate_primary_failure_to_queued_duplicates": "a failure: the copies keep their own id",
    "app/services/messaging/kafka/handlers/record.py:_trigger_next_queued_duplicate": "a failure: the copies keep their own id",
    "app/services/messaging/kafka/handlers/record.py:on_message_abandoned": "sets FAILED only: the copies keep their own id",
    "app/events/events.py:_dispatch_event": OWN,
    "app/events/events.py:_leave_old_copy": OWN,
    "app/modules/transformers/graphdb.py:apply": OWN,
    "app/modules/transformers/graphdb.py:_write_record_metadata": OWN,
    "app/modules/transformers/sink_orchestrator.py:_update_indexing_status": OWN,
    "app/modules/transformers/swap_commit.py:commit": OWN,
    "app/modules/transformers/swap_commit.py:_confirm_after_commit": "back to the copy the record held before its own run",
    "app/events/events.py:_begin_swap": EVENT,
    "app/events/events.py:_put_back_kept_record": EVENT,
    "app/indexing_main.py:recover_in_progress_records": EVENT,
    "app/modules/indexing/pdf_page_limit_audit.py:_note": EVENT,
    "app/modules/ocr/viewing.py:keep_layer": EVENT,
    "app/services/messaging/kafka/handlers/record.py:_repair_membership_after_give_up": EVENT,
    "app/modules/transformers/blob_storage.py:_switch_mapping": "the mapping of the stored copy, not a record",
    "app/modules/transformers/blob_storage.py:_map_reconciliation_document": "the mapping of the stored copy, not a record",
    **{f"app/services/graph_db/{provider}:update_queued_duplicates_status": "called by the three of the pipeline and the handler above" for provider in (
        "arango/arango_http_provider.py", "neo4j/neo4j_provider.py", "postgres/sync_state.py")},
    # On a record in memory, which a run or a save then writes.
    "app/events/events.py:_orchestrate_via_services": OWN,
    **{f"app/events/processor.py:{run}": OWN for run in (
        "resume_from_checkpoint", "process_image", "process_pdf_with_pdf_plumber", "process_pdf_with_docling", "process_pdf_document_with_ocr",
        "process_docx_document", "process_blocks", "process_excel_document", "process_delimited_document", "process_html_document",
        "process_plain_text_document", "process_md_document", "process_code_document", "process_pptx_document", "process_sql_structured_data",
        "process_structured_document")},
    "app/modules/pipeline/stages/record_io.py:_context": OWN,
    "app/services/messaging/kafka/handlers/record.py:_index_from_blob": "a rebuild: the id the record has",
    "app/api/routes/chatbot.py:_upload_chat_attachments": "a new id for each upload",
    "app/connectors/core/base/data_processor/data_source_entities_processor.py:_process_record_body": "the id the record already has",
    "app/connectors/core/base/data_processor/data_source_entities_processor.py:_move_records": "the id the record already has",
    "app/modules/retrieval/retrieval_service.py:_build_container_clauses": READS,
    "app/modules/retrieval/selection_scope.py:should_clauses": READS,
    "app/utils/chat_helpers.py:enrich_virtual_record_id_to_result_with_fk_children": READS,
    "app/utils/fetch_full_record.py:resolve": READS,
    "app/utils/storage_move.py:post_move_tree": EVENT,
}
RELEASES = {"update_queued_duplicates_status", "taken_index_fields"}
# What ``_writers`` looks for: a file that says none of these holds none.
WRITER_NAMES = {"virtualRecordId", "virtual_record_id", *RELEASES}
CALLED_AFTER_ASKING = {"_attach_to_finished_twin": "_reuse_finished_duplicate", "_repoint_twins": "finish"}


def _name(call: ast.Call) -> str:
    return getattr(call.func, "attr", getattr(call.func, "id", ""))


def _not_none(value: ast.expr) -> bool:
    return not (isinstance(value, ast.Constant) and value.value is None)


def _sets_the_id(node: ast.AST, *, writes: bool) -> bool:
    """``{"virtualRecordId": x}`` or ``virtualRecordId=x`` in a function that writes, ``record.virtual_record_id = x``, ``doc["virtualRecordId"] = x``."""
    if isinstance(node, ast.Dict):
        return writes and any(
            isinstance(key, ast.Constant) and key.value == "virtualRecordId" and _not_none(value) for key, value in zip(node.keys, node.values, strict=True))
    if isinstance(node, ast.Call):
        return writes and any(keyword.arg == "virtualRecordId" and _not_none(keyword.value) for keyword in node.keywords)
    if not isinstance(node, ast.Assign | ast.AnnAssign) or node.value is None or not _not_none(node.value):
        return False
    return any(
        (isinstance(target, ast.Attribute) and target.attr == "virtual_record_id" and getattr(target.value, "id", "") != "self")
        or (isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) and target.slice.value == "virtualRecordId")
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
    )


def _writers(path: Path) -> dict[str, bool]:
    """Function name -> whether it asks, for each function that writes the id of a stored copy or releases waiting files."""
    found = {}
    for function in ast.walk(ast.parse(path.read_bytes())):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        nodes = list(ast.walk(function))
        calls = {_name(n) for n in nodes if isinstance(n, ast.Call)}
        if calls & RELEASES or any(_sets_the_id(n, writes=bool(calls & WRITES)) for n in nodes):
            found[function.name] = "copy_is_of" in calls
    return found


def _files(*names: str) -> list[Path]:
    """The files that say one of ``names``: parsing every file of the app takes a slow machine over a minute."""
    root, wanted = Path(app.__file__).parent, [name.encode() for name in names]
    paths = [path for path in sorted(root.rglob("*.py")) if path.relative_to(root).parts[0] != "ee"]
    return [path for path in paths if any(name in text for text in [path.read_bytes()] for name in wanted)]


@pytest.mark.parametrize("statement", [
    'graph.update_node(key, "records", {"virtualRecordId": twin["virtualRecordId"]})', "graph.update_node(key, dict(virtualRecordId=vrid))",
    "record.virtual_record_id = twin.virtual_record_id", 'doc["virtualRecordId"] = twin["virtualRecordId"]',
])
def test_each_way_to_write_the_id_is_seen(tmp_path: Path, statement: str) -> None:
    (tmp_path / "new.py").write_text(f"def hand_over(graph, key, doc, record, twin, vrid):\n    {statement}\n")
    assert _writers(tmp_path / "new.py") == {"hand_over": False}


def test_every_place_that_hands_over_a_copy_asks() -> None:
    root = Path(app.__file__).parent.parent
    found = {f"{path.relative_to(root)}:{name}": asks for path in _files(*WRITER_NAMES) for name, asks in _writers(path).items()}
    unknown = sorted(set(found) - set(KNOWN))
    assert not unknown, f"writes a record's virtualRecordId: ask copy_is_of first, or say in KNOWN why it need not: {unknown}"
    assert sorted(set(KNOWN) - set(found)) == [], "no longer there: take it out of KNOWN"
    assert [place for place, why in KNOWN.items() if why == ASKS and not found[place]] == []


def test_the_writes_after_the_question_have_no_other_caller() -> None:
    callers: dict[str, set[str]] = {name: set() for name in CALLED_AFTER_ASKING}
    for path in _files(*CALLED_AFTER_ASKING):
        for function in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                for name in callers.keys() & {_name(n) for n in ast.walk(function) if isinstance(n, ast.Call)}:
                    callers[name].add(function.name)
    assert callers == {name: {caller} for name, caller in CALLED_AFTER_ASKING.items()}
