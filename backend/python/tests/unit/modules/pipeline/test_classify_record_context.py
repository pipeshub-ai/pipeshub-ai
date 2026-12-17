"""What the classification call is told about a file beyond its name, and the status it gives back."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.blocks import BlocksContainer, SemanticMetadata
from app.modules.pipeline.stages.classify_io import GraphClassifyIO
from app.modules.transformers.document_extraction import (
    DocumentClassification,
    DocumentExtraction,
    SubCategories,
    semantic_metadata_from_classification,
)
from app.utils import record_reader

_TRAIL = {
    "nodes": {
        "app": {"id": "app", "type": "app", "name": "SharePoint"},
        "lib": {"id": "lib", "type": "recordGroup", "name": "Legale", "groupType": "DRIVE"},
        "root": {"id": "root", "type": "record", "name": "root"},
        "f1": {"id": "f1", "type": "record", "name": "Contratti\n2026"},
        "f2": {"id": "f2", "type": "record", "name": "bozze"},
    },
    "parents": {
        "r1": [{"parent_id": "f2", "parent_type": "record", "via": "nodeRelations"}],
        "f2": [{"parent_id": "f1", "parent_type": "record", "via": "nodeRelations"}],
        "f1": [{"parent_id": "root", "parent_type": "record", "via": "nodeRelations"}],
        "root": [{"parent_id": "lib", "parent_type": "recordGroup", "via": "belongsTo"}],
        "lib": [{"parent_id": "app", "parent_type": "app", "via": "belongsTo"}],
    },
}


def _io(document: dict, adjacency: dict | Exception) -> tuple[GraphClassifyIO, AsyncMock]:
    io = GraphClassifyIO.__new__(GraphClassifyIO)
    classifier = AsyncMock(return_value=None)
    io._classifier = classifier
    io._job = SimpleNamespace(record_ids=("r1",), org_id="org-1")
    io._documents = {"r1": document}
    io._record_context_lines = None
    io._sink = SimpleNamespace(entity_resolution_mode=lambda: "off")
    read = AsyncMock(side_effect=adjacency) if isinstance(adjacency, Exception) else AsyncMock(return_value=adjacency)
    io._graph = SimpleNamespace(get_record_parent_adjacency=read)
    return io, classifier


_DOCUMENT = {
    "recordName": "contratto.docx", "recordType": "FILE",
    "sourceCreatedAtTimestamp": 1767225600000, "sourceLastModifiedTimestamp": 1773446400000,
}


async def test_the_folder_and_dates_are_sent_with_the_name_and_type() -> None:
    io, classifier = _io(_DOCUMENT, _TRAIL)
    await io.classify(BlocksContainer(), "org-1", [])
    # The library's own top folder ("root") says nothing and is left out; a line break in a name cannot start a line.
    context = "Folder: SharePoint / Legale / Contratti 2026 / bozze\nCreated: 2026-01-01\nLast modified: 2026-03-14\n"
    assert classifier.await_args.args[3:] == ("contratto.docx", "FILE", context)
    header = DocumentExtraction._record_header("contratto.docx", "FILE", context)
    assert header == "# File Metadata:\nFile name: contratto.docx\nFile type: FILE\n" + context
    # The trail is read once for the fingerprint and the call together.
    assert (await io.classify_config(io._job))["record"] == ["contratto.docx", "FILE", context]
    assert io._graph.get_record_parent_adjacency.await_count == 1
    # Asked to raise: the stores answer a failed read as the empty adjacency, which is what a record with no folder has.
    assert io._graph.get_record_parent_adjacency.await_args.kwargs == {"raise_on_error": True}


async def test_a_record_with_no_folder_or_dates_sends_the_header_as_before() -> None:
    io, classifier = _io({"recordName": "note.txt", "recordType": "FILE", "sourceCreatedAtTimestamp": None}, {})
    await io.classify(BlocksContainer(), "org-1", [])
    assert classifier.await_args.args[5] == ""
    assert DocumentExtraction._record_header("note.txt", "FILE") == "# File Metadata:\nFile name: note.txt\nFile type: FILE\n"


async def test_a_folder_read_that_fails_fails_the_job_instead_of_changing_its_fingerprint() -> None:
    io, classifier = _io(_DOCUMENT, RuntimeError("store down"))
    with pytest.raises(RuntimeError):
        await io.classify_config(io._job)
    classifier.assert_not_awaited()


@pytest.mark.parametrize(("status", "stored", "line"), [
    ("final", "final", "Document Status: Final"), ("draft", "draft", "Document Status: Draft"), ("unknown", None, None),
])
def test_the_status_is_stored_and_shown_only_when_known(status: str, stored: str | None, line: str | None) -> None:
    classification = DocumentClassification(
        departments=[], category="Legal", subcategories=SubCategories(level1="Contract", level2="", level3=""),
        languages=["Italian"], topics=[], summary="s", document_status=status,
    )
    metadata = semantic_metadata_from_classification(classification)
    assert metadata.document_status == stored
    assert ([text for text in metadata.to_llm_context() if text.startswith("Document Status")] or [None]) == [line]


def test_a_classification_stored_before_the_status_existed_still_loads() -> None:
    assert SemanticMetadata(summary="s").document_status is None
    assert DocumentClassification.model_fields["document_status"].default == "unknown"
    assert "document_status" in record_reader._MODEL_WRITTEN_FIELDS


async def test_a_date_no_calendar_holds_is_left_out_and_the_record_is_still_classified() -> None:
    """A push takes any positive timestamp; one past the year 9999 must not fail every classify attempt."""
    io, classifier = _io({**_DOCUMENT, "sourceLastModifiedTimestamp": 253402300800000, "sourceCreatedAtTimestamp": 1e300}, {})
    await io.classify(BlocksContainer(), "org-1", [])
    assert classifier.await_args.args[5] == ""


def test_a_name_that_spells_a_placeholder_is_sent_as_it_is() -> None:
    header = DocumentExtraction._record_header("report_{record_context}_{record_type}.pdf", "FILE", "Folder: a / {record_name}\n")
    assert header == "# File Metadata:\nFile name: report_{record_context}_{record_type}.pdf\nFile type: FILE\nFolder: a / {record_name}\n"
