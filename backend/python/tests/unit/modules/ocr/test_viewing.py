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
        "rec-1", RECORDS, {OCR_LAYER_DOCUMENT_ID: "new-doc", OCR_LAYER_REV: "rev-1"},
        # The revision, the virtual record and the name the run began with (None: the field is absent).
        {"contentRev": "rev-1", "virtualRecordId": "vr-1", OCR_LAYER_DOCUMENT_ID: None},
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


async def test_a_run_that_lost_to_another_names_nothing_and_purges_only_its_own_copy() -> None:
    """Two runs began with the record naming old-doc; the other one named its copy first, so this write's
    expectation (old-doc) no longer holds."""
    graph, blob = _graph(won=False), _blob()
    await _keep(graph, blob, _done(), stored="old-doc")

    assert graph.update_node_fields_if_match.await_args.args[3][OCR_LAYER_DOCUMENT_ID] == "old-doc"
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


@pytest.fixture
def private(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The release switch on and a resolver that reads the org's mode as Private."""
    monkeypatch.setenv("PIPESHUB_PRIVATE_AI_MODES", "true")
    resolver = MagicMock()
    resolver.resolve_for_indexing = AsyncMock(return_value=MagicMock(private=True))
    monkeypatch.setattr("app.ai_mode.runtime.shared_resolver", lambda _config: resolver)
    return resolver


NAMED = {"contentRev": "rev-2", OCR_LAYER_DOCUMENT_ID: "d", OCR_LAYER_REV: "rev-1"}


async def _name(graph: MagicMock) -> tuple[str, str] | None:
    return await viewing.layer_name(graph, MagicMock(), MagicMock(), org_id="org-1", record_id="rec-1")


@pytest.mark.parametrize(
    ("doc", "named"),
    [
        (NAMED, ("d", "rev-1")),
        ({"contentRev": "rev-1"}, None),
        ({OCR_LAYER_DOCUMENT_ID: "d", OCR_LAYER_REV: None}, None),
        (None, None),
    ],
    ids=["named", "none", "no-revision", "no-record"],
)
async def test_the_name_and_its_revision_are_read_for_the_source_check(
    private: MagicMock, doc: dict[str, Any] | None, named: tuple[str, str] | None,
) -> None:
    # The record's own contentRev is not what decides: the route hashes the bytes the source holds now.
    assert await _name(_graph(doc=doc)) == named


@pytest.mark.parametrize("why", ["switch-off", "cloud", "mode-unreadable"])
async def test_no_layer_is_named_unless_the_writers_gate_is_open(
    private: MagicMock, monkeypatch: pytest.MonkeyPatch, why: str,
) -> None:
    if why == "switch-off":
        monkeypatch.setenv("PIPESHUB_PRIVATE_AI_MODES", "false")
    elif why == "cloud":
        private.resolve_for_indexing = AsyncMock(return_value=MagicMock(private=False))
    else:
        private.resolve_for_indexing = AsyncMock(side_effect=RuntimeError("config store down"))
    graph = _graph(doc=NAMED)

    assert await _name(graph) is None
    if why != "mode-unreadable":
        graph.get_document.assert_not_awaited()


async def test_a_layer_over_the_size_cap_or_not_a_pdf_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(blob: MagicMock) -> bytes | None:
        return await viewing.read_layer(blob, MagicMock(), org_id="org-1", record_id="rec-1", document_id="d")

    assert await read(_blob()) == LAYERED
    monkeypatch.setattr(viewing, "max_layer_bytes", lambda: len(LAYERED) - 1)
    assert await read(_blob()) is None
    monkeypatch.undo()
    html = _blob()
    html.read_binary_from_storage = AsyncMock(return_value=b"<html>")
    assert await read(html) is None
    gone = _blob()
    gone.read_binary_from_storage = AsyncMock(side_effect=RuntimeError("404"))
    assert await read(gone) is None


async def test_an_oversize_layer_is_refused_by_the_store_before_it_is_read_whole() -> None:
    """The cap goes to the storage read, so a layer larger than its original is never held whole to be measured."""
    from app.modules.transformers.blob_storage import StoredObjectTooLarge

    blob = _blob()
    blob.read_binary_from_storage = AsyncMock(side_effect=StoredObjectTooLarge("d"))
    logger = MagicMock()

    assert await viewing.read_layer(blob, logger, org_id="org-1", record_id="rec-1", document_id="d") is None
    blob.read_binary_from_storage.assert_awaited_once_with("org-1", "d", max_bytes=viewing.max_layer_bytes())
    logger.warning.assert_not_called()
