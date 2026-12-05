"""The layered copy kept for viewing: stored beside the processed copy, named on the record with its revision, and
taken off (and purged) by a run that makes no layer for that revision."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.ocr import viewing
from app.modules.ocr.pipeline import OcrOutcome
from app.modules.ocr.result import OcrIdentity
from app.modules.ocr.viewing import OCR_LAYER_DOCUMENT_ID, OCR_LAYER_REV

RECORDS = CollectionNames.RECORDS.value
LAYERED = b"%PDF-1.7 layered"
IDENTITY = OcrIdentity.of("cpu_local", "tesseract", "5.5.0", lang="eng")


def _blob(saved: str | None = "new-doc") -> MagicMock:
    blob = MagicMock()
    blob.save_binary_to_storage = AsyncMock(return_value=(saved, 10))
    blob.purge_document = AsyncMock(return_value=1)
    blob.read_binary_from_storage = AsyncMock(return_value=LAYERED)
    return blob


def _graph(*, won: bool = True, doc: dict[str, Any] | None = None) -> MagicMock:
    graph = MagicMock()
    graph.update_node_fields_if_match = AsyncMock(return_value=won)
    graph.get_document = AsyncMock(return_value=doc)
    return graph


async def _keep(graph: MagicMock, blob: MagicMock | None, outcome: OcrOutcome | None, stored: str | None = None, rev: str | None = "rev-1") -> None:
    await viewing.keep_layer(
        graph, blob, MagicMock(), org_id="org-1", record_id="rec-1", virtual_record_id="vr-1",
        content_rev=rev, outcome=outcome, stored=stored,
    )


def _done(status: str = "done") -> OcrOutcome:
    return OcrOutcome(status, LAYERED, IDENTITY, (1,))  # type: ignore[arg-type]


@pytest.mark.parametrize("status", ["done", "partial"])
async def test_a_layered_copy_is_stored_beside_the_processed_copy_and_named_with_its_revision(status: str) -> None:
    graph, blob = _graph(), _blob()
    await _keep(graph, blob, _done(status))

    args, kwargs = blob.save_binary_to_storage.await_args
    assert args[0:2] == ("org-1", "rec-1")
    assert args[2].startswith("ocr-layer-") and args[2].endswith(".pdf")
    assert args[3:] == ("pdf", "application/pdf", LAYERED)
    # The folder the virtual record's purge removes (record, connector, collection deletes; re-index onto new content).
    assert kwargs == {"document_path": "records/vr-1"}
    graph.update_node_fields_if_match.assert_awaited_once_with(
        "rec-1", RECORDS, {OCR_LAYER_DOCUMENT_ID: "new-doc", OCR_LAYER_REV: "rev-1"}, {"contentRev": "rev-1"},
    )
    blob.purge_document.assert_not_awaited()


async def test_the_copy_it_replaces_is_purged() -> None:
    graph, blob = _graph(), _blob()
    await _keep(graph, blob, _done(), stored="old-doc")

    blob.purge_document.assert_awaited_once_with("org-1", "old-doc")


async def test_a_copy_of_a_revision_the_record_left_is_purged_and_never_named() -> None:
    graph, blob = _graph(won=False), _blob()
    await _keep(graph, blob, _done(), stored="old-doc")

    blob.purge_document.assert_awaited_once_with("org-1", "new-doc")


@pytest.mark.parametrize("outcome", [None, OcrOutcome("not_needed", b"%PDF"), OcrOutcome("skipped", b"%PDF")],
                         ids=["no-ocr-route", "not-needed", "skipped"])
async def test_a_run_that_makes_no_layer_takes_the_old_one_off_and_purges_it(outcome: OcrOutcome | None) -> None:
    graph, blob = _graph(), _blob()
    await _keep(graph, blob, outcome, stored="old-doc")

    blob.save_binary_to_storage.assert_not_awaited()
    graph.update_node_fields_if_match.assert_awaited_once_with(
        "rec-1", RECORDS, {OCR_LAYER_DOCUMENT_ID: None, OCR_LAYER_REV: None}, {OCR_LAYER_DOCUMENT_ID: "old-doc"},
        unset=[OCR_LAYER_DOCUMENT_ID, OCR_LAYER_REV],
    )
    blob.purge_document.assert_awaited_once_with("org-1", "old-doc")


async def test_a_failed_store_takes_the_old_layer_off_rather_than_keep_another_engines_copy() -> None:
    graph, blob = _graph(), _blob(saved=None)
    await _keep(graph, blob, _done(), stored="old-doc")

    blob.purge_document.assert_awaited_once_with("org-1", "old-doc")


async def test_nothing_is_written_without_a_layer_or_a_name_to_remove() -> None:
    graph, blob = _graph(), _blob()
    await _keep(graph, blob, None)
    await _keep(graph, blob, OcrOutcome("not_needed", b"%PDF"))
    await _keep(graph, blob, _done(), rev=None)

    blob.save_binary_to_storage.assert_not_awaited()
    graph.update_node_fields_if_match.assert_not_awaited()


async def test_a_storage_failure_never_fails_the_record() -> None:
    graph, blob = _graph(), _blob()
    blob.save_binary_to_storage = AsyncMock(side_effect=RuntimeError("storage down"))
    await _keep(graph, blob, _done())
    await _keep(graph, None, _done())


@pytest.mark.parametrize(
    ("doc", "served"),
    [
        ({"contentRev": "rev-1", OCR_LAYER_DOCUMENT_ID: "d", OCR_LAYER_REV: "rev-1"}, True),
        ({"contentRev": "rev-2", OCR_LAYER_DOCUMENT_ID: "d", OCR_LAYER_REV: "rev-1"}, False),
        ({"contentRev": "rev-1"}, False),
        ({"contentRev": None, OCR_LAYER_DOCUMENT_ID: "d", OCR_LAYER_REV: None}, False),
        (None, False),
    ],
    ids=["current", "older-revision", "none", "no-revision", "no-record"],
)
async def test_only_a_layer_of_the_current_revision_is_read(doc: dict[str, Any] | None, served: bool) -> None:
    blob = _blob()
    got = await viewing.stored_layer(_graph(doc=doc), blob, MagicMock(), org_id="org-1", record_id="rec-1")

    assert got == (LAYERED if served else None)
    assert blob.read_binary_from_storage.await_count == int(served)
