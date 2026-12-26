"""The (incoming, stored) matrix of ``DataSourceEntitiesProcessor._process_record``, and what the processor does for each case.

The golden table (``tests/unit/connectors/core/golden/process_record_golden.json``) was captured from the processor as it stood at
the commit named in the file, before any refactor of ``_process_record``. A change to the processor must reproduce it row for row;
regenerate it only for a behaviour change that is meant, and say so in the change:

    cd backend/python && python -m tests.support.process_record_matrix [--check]

Each case is a point of the product of: what the connector sends (kind, revision, file type, requested status, placeholder, origin,
whether the write publishes an index event) and what is stored (status, placeholder, trash state), plus new records.
The outcome is what the save leaves for indexing: whether anything was written, the status it stores, whether an index event is
asked for, which indexing fields it keeps, and whether a trashed record was restored (and re-queued by the restore).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import (
    Connectors,
    DeleteSource,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
    _requests_index_event,
)
from app.models.entities import CodeFileRecord, FileRecord, Record, RecordType

GOLDEN = Path(__file__).resolve().parents[1] / "unit" / "connectors" / "core" / "golden" / "process_record_golden.json"
COLUMNS = (
    "kind", "revision", "file_type", "incoming_status", "incoming_placeholder", "origin", "publishes",
    "stored_status", "stored_placeholder", "trash",
)
OUTCOME = ("written", "status", "event", "keeps_parsing", "keeps_md5", "restored", "restore_reindexes")

STATUSES = [s.value for s in ProgressStatus]
# What a write that is not a plain sync can leave out of the product: a trashed record is read for a few stored statuses only.
TRASH_STATUSES = (
    ProgressStatus.COMPLETED.value, ProgressStatus.NOT_STARTED.value, ProgressStatus.AUTO_INDEX_OFF.value,
    ProgressStatus.FAILED.value, ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
)


def cases() -> list[tuple]:
    out: list[tuple] = []
    incoming = itertools.product(
        ("file", "code"), ("same", "changed"), ("same", "mime", "extension"),
        (ProgressStatus.QUEUED.value, ProgressStatus.AUTO_INDEX_OFF.value), (False, True), ("CONNECTOR", "UPLOAD"), (True, False),
    )
    for kind, revision, file_type, status, placeholder, origin, publishes in incoming:
        if kind == "code" and (file_type == "mime" or origin == "UPLOAD"):
            continue  # a code file's type is its extension, and a code file is never an upload
        if placeholder and (file_type != "same" or origin == "UPLOAD" or not publishes):
            continue  # a stub carries neither a type of its own nor an upload origin
        if origin == "UPLOAD" and (kind != "file" or not publishes):
            continue
        head = (kind, revision, file_type, status, placeholder, origin, publishes)
        out.append((*head, None, False, "none"))  # a record not stored yet
        for stored_status, stored_placeholder in itertools.product(STATUSES, (False, True)):
            out.append((*head, stored_status, stored_placeholder, "none"))
        out.extend((*head, stored_status, False, delete_source) for delete_source in ("CONNECTOR", "USER") for stored_status in TRASH_STATUSES)
    return out


def _processor() -> DataSourceEntitiesProcessor:
    processor = DataSourceEntitiesProcessor(MagicMock(), MagicMock(), AsyncMock())
    processor.org_id = "org-1"
    return processor


def _incoming(kind: str, revision: str, file_type: str, status: str, placeholder: bool, origin: str) -> Record:
    common: dict[str, Any] = {
        "org_id": "org-1", "external_record_id": "ext-1", "external_revision_id": "rev-1" if revision == "same" else "rev-2",
        "version": 0, "origin": OriginTypes(origin), "connector_name": Connectors.GITHUB if kind == "code" else Connectors.GOOGLE_DRIVE,
        "connector_id": "c1", "is_placeholder": placeholder,
    }
    if kind == "code":
        record: Record = CodeFileRecord(
            **common, id="incoming-1", record_name="app.go" if file_type == "extension" else "app.py",
            record_type=RecordType.CODE_FILE, mime_type="text/x-python", file_path="src/app.py",
        )
    else:
        record = FileRecord(
            **common, id="incoming-1", record_name="a.docx" if file_type == "extension" else "a.pdf", record_type=RecordType.FILE,
            is_file=True, mime_type="application/msword" if file_type == "mime" else "application/pdf",
        )
    record.indexing_status = status
    return record


def _stored(kind: str, status: str, placeholder: bool, trash: str) -> Record:
    fields: dict[str, Any] = {
        "id": "stored-1", "org_id": "org-1", "external_record_id": "ext-1", "external_revision_id": "rev-1", "version": 1,
        "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.GITHUB if kind == "code" else Connectors.GOOGLE_DRIVE,
        "connector_id": "c1", "indexing_status": status, "parsing_status": ProgressStatus.COMPLETED.value,
        "extraction_status": ProgressStatus.COMPLETED.value, "md5_hash": "stored-md5", "size_in_bytes": 2048,
        "storage_document_id": "doc-1", "is_placeholder": placeholder,
        "record_name": "app.py" if kind == "code" else "a.pdf", "mime_type": "text/x-python" if kind == "code" else "application/pdf",
        "record_type": RecordType.CODE_FILE if kind == "code" else RecordType.FILE,
    }
    if trash != "none":
        fields.update(is_deleted=True, delete_source=DeleteSource(trash), delete_batch_id="batch-1")
    # The row a save reads is a base Record, never the typed one (no file_path).
    return Record(**fields)


async def outcome_of(case: tuple) -> list:
    kind, revision, file_type, status, placeholder, origin, publishes, stored_status, stored_placeholder, trash = case
    incoming = _incoming(kind, revision, file_type, status, placeholder, origin)
    stored = None if stored_status is None else _stored(kind, stored_status, stored_placeholder, trash)
    store = AsyncMock()
    store.get_record_by_external_id = AsyncMock(return_value=stored)
    store.get_record_by_key = AsyncMock(return_value=None)
    store.get_record_group_by_external_id = AsyncMock(return_value=None)
    store.restore_records = AsyncMock(return_value=[stored.id] if stored is not None else [])
    try:
        processed, _ = await _processor()._process_record(incoming, [], store, publishes_event=publishes)
    except Exception as exc:  # a raise is an outcome too: the refactor must raise the same
        return ["raises", type(exc).__name__, None, None, None, None, None]
    restored = store.restore_records.await_count > 0
    reindexes = restored and "set" in store.restore_records.await_args.args[0][0]
    if processed is None:
        return [False, None, False, None, None, restored, reindexes]
    return [
        True, processed.indexing_status, _requests_index_event(processed),
        processed.parsing_status == ProgressStatus.COMPLETED.value if stored is not None else None,
        processed.md5_hash == "stored-md5" if stored is not None else None,
        restored, reindexes,
    ]


async def table() -> dict:
    rows = [[*case, *await outcome_of(case)] for case in cases()]
    return {"columns": [*COLUMNS, *OUTCOME], "rows": rows}


def render(data: dict, source_commit: str) -> str:
    head = {"captured_from": source_commit, "what": "_process_record outcomes before any refactor of it; see process_record_matrix.py"}
    lines = ",\n".join("    " + json.dumps(row, separators=(",", ":")) for row in data["rows"])
    return (
        '{\n  "meta": ' + json.dumps(head) + ',\n  "columns": ' + json.dumps(data["columns"]) + ',\n  "rows": [\n' + lines + "\n  ]\n}\n"
    )


def main(argv: list[str]) -> int:
    commit = "bcbb87cf7"
    fresh = asyncio.run(table())
    if "--check" in argv:
        saved = json.loads(GOLDEN.read_text())
        bad = [r for r, s in zip(fresh["rows"], saved["rows"], strict=False) if r != s]
        print(f"{len(bad)} of {len(saved['rows'])} rows differ")
        return 1 if bad or len(fresh["rows"]) != len(saved["rows"]) else 0
    GOLDEN.write_text(render(fresh, commit))
    print(f"wrote {len(fresh['rows'])} rows to {GOLDEN}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
