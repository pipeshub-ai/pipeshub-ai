"""The PDF dispatch with the generic OCR route: cloud takes today's route, a Private mode parses a layered copy."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.events.events import EventProcessor
from app.modules.ocr.pipeline import OcrOutcome
from app.modules.ocr.provider import OcrModelNotLocalError, OcrProvider
from app.modules.ocr.result import OcrIdentity
from tests.support.pdf_samples import blank_pdf, text_pdf
from tests.unit.modules.ocr.fakes import (
    AZURE_DI,
    FakeConfig,
    cloud_vision,
    models,
    resolver,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

LAYERED = b"%PDF-1.7 layered copy"


@pytest.fixture(autouse=True)
def _default_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PDF_DOCLING_MAX_PAGES", raising=False)
    monkeypatch.setenv("ENABLE_PDFPLUMBER_PROCESSOR", "false")


def _event_processor(document: dict[str, Any] | None, *, with_resolver: bool = True) -> tuple[EventProcessor, MagicMock]:
    async def parsed(*_args: object, **_kwargs: object) -> AsyncIterator[object]:
        yield MagicMock()

    processor = MagicMock()
    processor._note_unreadable_pages = AsyncMock()
    for name in ("process_pdf_with_docling", "process_pdf_with_pdf_plumber", "process_pdf_document_with_ocr"):
        setattr(processor, name, MagicMock(side_effect=parsed))
    config = FakeConfig(document)
    ep = EventProcessor(
        MagicMock(), processor, AsyncMock(), config,  # type: ignore[arg-type]
        ai_mode_resolver=resolver(config) if with_resolver else None,
    )
    return ep, processor


async def _dispatch(ep: EventProcessor, content: bytes) -> None:
    async for _ in ep._dispatch_pdf_binary(
        record_name="a.pdf", record_id="rec-1", record_version=1, connector="KB",
        org_id="org-1", pdf_binary=content, virtual_record_id="vr-1",
    ):
        pass


def _calls(processor: MagicMock) -> tuple[int, int, int]:
    return (
        processor.process_pdf_document_with_ocr.call_count,
        processor.process_pdf_with_docling.call_count,
        processor.process_pdf_with_pdf_plumber.call_count,
    )


GOLDEN = [
    ("no-mode-scan", None, "scan", (1, 0, 0)),
    ("no-mode-text", None, "text", (0, 1, 0)),
    ("cloud-scan", models("cloud", llm=[cloud_vision()]), "scan", (1, 0, 0)),
    ("cloud-text", models("cloud"), "text", (0, 1, 0)),
    ("cloud-azure-scan", models("cloud", ocr=[AZURE_DI]), "scan", (1, 0, 0)),
    ("cloud-azure-and-vision-scan", models("cloud", ocr=[AZURE_DI], llm=[cloud_vision()]), "scan", (1, 0, 0)),
]


@pytest.mark.parametrize(("name", "document", "kind", "calls"), GOLDEN, ids=[g[0] for g in GOLDEN])
@pytest.mark.parametrize("with_resolver", [True, False], ids=["resolver", "no-resolver"])
async def test_cloud_and_no_mode_take_todays_route(
    name: str, document: dict[str, Any] | None, kind: str, calls: tuple[int, int, int], with_resolver: bool
) -> None:
    ep, processor = _event_processor(document, with_resolver=with_resolver)
    with patch("app.events.events.ocr_pipeline.add_text_layer", new_callable=AsyncMock) as layer:
        await _dispatch(ep, blank_pdf(pages=3) if kind == "scan" else text_pdf(pages=2))

    assert _calls(processor) == calls
    layer.assert_not_called()


async def test_pages_the_ocr_route_could_not_read_are_said_on_the_record() -> None:
    """A partial read: the parse of the layered copy succeeds, and the record still names the page left unread."""
    ep, processor = _event_processor(models("cpu"))
    outcome = OcrOutcome(
        "partial", LAYERED, OcrIdentity.of("cpu_local", "tesseract", "5.5.0"), (1, 3), {2: "low_confidence"},
    )
    with patch("app.events.events.ocr_pipeline.add_text_layer", new_callable=AsyncMock, return_value=outcome):
        await _dispatch(ep, blank_pdf(pages=3))

    processor._note_unreadable_pages.assert_awaited_once_with("rec-1", [2])
    assert _calls(processor) == (0, 1, 0)


async def test_a_private_scan_is_parsed_from_its_layered_copy_never_by_todays_ocr_route() -> None:
    ep, processor = _event_processor(models("cpu"))
    original = blank_pdf(pages=3)
    outcome = OcrOutcome("done", LAYERED, OcrIdentity.of("cpu_local", "tesseract", "5.5.0"), (1, 2, 3))
    with patch("app.events.events.ocr_pipeline.add_text_layer", new_callable=AsyncMock, return_value=outcome) as layer:
        await _dispatch(ep, original)

    assert layer.await_args.args[0] == original
    assert type(layer.await_args.args[1]).__name__ == "CpuOcrProvider"
    assert _calls(processor) == (0, 1, 0)
    assert processor.process_pdf_with_docling.call_args.kwargs["pdf_binary"] == LAYERED


@pytest.mark.parametrize("status", ["not_needed", "skipped"])
async def test_a_private_pdf_without_a_layer_is_parsed_from_its_own_bytes(status: str) -> None:
    ep, processor = _event_processor(models("cpu"))
    original = blank_pdf(pages=2)
    with patch(
        "app.events.events.ocr_pipeline.add_text_layer", new_callable=AsyncMock,
        return_value=OcrOutcome(status, original),  # type: ignore[arg-type]
    ):
        await _dispatch(ep, original)

    assert _calls(processor) == (0, 1, 0)
    assert processor.process_pdf_with_docling.call_args.kwargs["pdf_binary"] == original


async def test_a_private_text_pdf_still_goes_through_the_page_check() -> None:
    ep, processor = _event_processor(models("cpu"))
    original = text_pdf(pages=2)
    with patch(
        "app.events.events.ocr_pipeline.add_text_layer", new_callable=AsyncMock,
        return_value=OcrOutcome("not_needed", original),
    ) as layer:
        await _dispatch(ep, original)

    layer.assert_awaited_once()
    assert _calls(processor) == (0, 1, 0)


async def test_a_gpu_mode_with_only_a_cloud_vision_model_sends_nothing_and_names_the_record() -> None:
    """Refused when the scanned page comes to be read (the provider is the refusal), so nothing is sent."""
    ep, processor = _event_processor(models("gpu_small", llm=[cloud_vision()]))

    async def read_the_scan(pdf: bytes, provider: OcrProvider, *args: object, **kwargs: object) -> object:
        return await provider.recognize(pdf, [1], timeout_s=60)

    with patch("app.events.events.ocr_pipeline.add_text_layer", side_effect=read_the_scan) as layer:
        with pytest.raises(OcrModelNotLocalError) as caught:
            await _dispatch(ep, blank_pdf(pages=1))

    assert caught.value.doc_id == "rec-1"
    layer.assert_called_once()
    assert _calls(processor) == (0, 0, 0)


async def test_the_indexing_container_gives_the_event_processor_a_resolver() -> None:
    from app.ai_mode.resolver import AiModeResolver
    from app.containers.utils.utils import ContainerUtils

    ep = await ContainerUtils().create_event_processor(MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock())

    assert isinstance(ep.ai_mode_resolver, AiModeResolver)


# --- the layered copy kept for viewing (app/modules/ocr/viewing.py) ---------------------------------------------


async def _dispatch_rev(ep: EventProcessor, content: bytes, stored_layer: str | None = None) -> None:
    async for _ in ep._dispatch_pdf_binary(
        record_name="a.pdf", record_id="rec-1", record_version=1, connector="KB",
        org_id="org-1", pdf_binary=content, virtual_record_id="vr-1", content_rev="rev-1",
        stored_layer=stored_layer,
    ):
        pass


def _layer_writes(ep: EventProcessor) -> list[Any]:
    """The record writes that name or remove a layer (the page-count write also uses this method)."""
    return [
        c for c in ep.graph_provider.update_node_fields_if_match.await_args_list
        if "ocrLayerDocumentId" in c.args[2]
    ]


def _storage(ep: EventProcessor) -> MagicMock:
    blob = ep.processor.sink_orchestrator.blob_storage
    blob.save_binary_to_storage = AsyncMock(return_value=("layer-doc", len(LAYERED)))
    blob.purge_document = AsyncMock(return_value=1)
    ep.graph_provider.update_node_fields_if_match = AsyncMock(return_value=True)
    return blob


async def test_a_private_scan_keeps_its_layered_copy_for_the_viewer() -> None:
    ep, _processor = _event_processor(models("cpu"))
    blob = _storage(ep)
    outcome = OcrOutcome("done", LAYERED, OcrIdentity.of("cpu_local", "tesseract", "5.5.0"), (1, 2, 3))
    with patch("app.events.events.ocr_pipeline.add_text_layer", new_callable=AsyncMock, return_value=outcome):
        await _dispatch_rev(ep, blank_pdf(pages=3))

    args, kwargs = blob.save_binary_to_storage.await_args
    assert args[5] == LAYERED and kwargs == {"document_path": "records/vr-1"}
    (write,) = _layer_writes(ep)
    assert write.args[2] == {"ocrLayerDocumentId": "layer-doc", "ocrLayerRev": "rev-1"}
    assert write.args[3] == {"contentRev": "rev-1", "virtualRecordId": "vr-1", "ocrLayerDocumentId": None}


@pytest.mark.parametrize(("name", "document", "kind", "calls"), GOLDEN, ids=[g[0] for g in GOLDEN])
async def test_cloud_and_no_mode_store_nothing_for_viewing(
    name: str, document: dict[str, Any] | None, kind: str, calls: tuple[int, int, int]
) -> None:
    ep, processor = _event_processor(document)
    blob = _storage(ep)
    await _dispatch_rev(ep, blank_pdf(pages=3) if kind == "scan" else text_pdf(pages=2))

    assert _calls(processor) == calls
    blob.save_binary_to_storage.assert_not_awaited()
    blob.purge_document.assert_not_awaited()
    assert _layer_writes(ep) == []


async def test_a_cloud_run_takes_off_a_layer_an_earlier_private_run_kept() -> None:
    ep, _processor = _event_processor(models("cloud"))
    blob = _storage(ep)
    await _dispatch_rev(ep, blank_pdf(pages=3), stored_layer="old-doc")

    blob.save_binary_to_storage.assert_not_awaited()
    blob.purge_document.assert_awaited_once_with("org-1", "old-doc")
