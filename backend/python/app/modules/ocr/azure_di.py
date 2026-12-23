"""The ``api`` backend: Azure AI Document Intelligence (``ocr`` entry with provider ``azureDI``).

Its words and lines come with polygons in the page's own unit (inches for a PDF), so they map straight onto the
contract's normalised boxes. Only the pages asked for are sent.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from app.ai_mode.provider_targets import entry_is_local
from app.config.constants.ai_models import AzureDocIntelligenceModel
from app.modules.ocr.provider import OcrBackendError, OcrEndpointNotLocalError
from app.modules.ocr.result import (
    OcrIdentity,
    OcrLine,
    OcrPage,
    OcrResult,
    OcrWord,
    normalized_box,
)
from app.modules.ocr.selection import OCR_MODEL_TYPE
from app.modules.pipeline.ai_mode import indexing_mode
from app.services.paid_cache.orphan import ensure_bound_record_alive


def _box(polygon: Sequence[Any], width: float, height: float) -> tuple[float, float, float, float]:
    xs = [float(p.x) for p in polygon]
    ys = [float(p.y) for p in polygon]
    return normalized_box(min(xs) / width, min(ys) / height, max(xs) / width, max(ys) / height)


def page_from_analysis(page: Any) -> OcrPage:  # noqa: ANN401 - the SDK's DocumentPage, read by attribute
    """One analysed page (``DocumentPage``) as an ``OcrPage``: each word goes to the line whose span holds it."""
    width, height = float(page.width or 0), float(page.height or 0)
    if width <= 0 or height <= 0:
        return OcrPage(int(page.page_number), ())
    spans = [
        (span.offset, span.offset + span.length, index)
        for index, line in enumerate(page.lines or [])
        for span in line.spans or []
    ]
    grouped: dict[int, list[OcrWord]] = {}
    for word in page.words or []:
        if not word.polygon or not (word.content or "").strip():
            continue
        start = word.span.offset if word.span is not None else -1
        owner = next((index for lo, hi, index in spans if lo <= start < hi), None)
        grouped.setdefault(owner if owner is not None else -1 - len(grouped), []).append(
            OcrWord(word.content, _box(word.polygon, width, height), word.confidence, None)
        )
    lines = []
    for index in sorted(grouped, key=lambda i: (i < 0, abs(i))):
        words = grouped[index]
        source = page.lines[index] if index >= 0 else None
        if source is not None and source.polygon:
            bbox = _box(source.polygon, width, height)
        else:
            bbox = (
                min(w.bbox[0] for w in words), min(w.bbox[1] for w in words),
                max(w.bbox[2] for w in words), max(w.bbox[3] for w in words),
            )
        lines.append(OcrLine(tuple(words), bbox))
    return OcrPage(int(page.page_number), tuple(lines))


def page_spec(wanted: Sequence[int]) -> str:
    """The ``pages`` argument for sorted, distinct page numbers: runs of consecutive pages as ranges ("1-500", "1-3,7"), so the
    request does not grow with the page count."""
    runs: list[list[int]] = []
    for n in wanted:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def _client(endpoint: str, api_key: str) -> Any:  # noqa: ANN401 - the SDK's async DocumentAnalysisClient
    from azure.ai.formrecognizer.aio import DocumentAnalysisClient
    from azure.core.credentials import AzureKeyCredential

    return DocumentAnalysisClient(endpoint=endpoint, credential=AzureKeyCredential(api_key))


class AzureDocumentIntelligenceProvider:
    MODEL = AzureDocIntelligenceModel.PREBUILT_DOCUMENT.value

    def __init__(self, entry: Mapping[str, Any], client_factory: Callable[[str, str], Any] = _client) -> None:
        self._entry = entry
        configuration = entry.get("configuration") if isinstance(entry.get("configuration"), Mapping) else {}
        self._endpoint = str(configuration.get("endpoint") or "")
        self._api_key = str(configuration.get("apiKey") or "")
        self._client_factory = client_factory

    @property
    def identity(self) -> OcrIdentity:
        return OcrIdentity.of("api", "azure-document-intelligence", self.MODEL)

    async def recognize(
        self, pdf: bytes, page_numbers: Sequence[int], *, timeout_s: float, script: str | None = None
    ) -> OcrResult:
        import asyncio

        if not self._endpoint or not self._api_key:
            raise OcrBackendError("The Azure Document Intelligence entry has no endpoint or key")
        # Both checks sit at the submission, which every route reaches, and outside the try below, so neither stop is
        # read as an outage and retried.
        # Billed per page: a record deleted since its parse started is not sent.
        await ensure_bound_record_alive("ocr")
        # The mode is read here, not only when the route chose Azure: a workspace may have turned private since, and a
        # private one sends pages only to a service on its own network. It is the last read before the submission (after
        # the deletion check, which may wait on a store), so a switch made while that check waited is seen.
        if (await indexing_mode()).private and not entry_is_local(OCR_MODEL_TYPE, self._entry):
            raise OcrEndpointNotLocalError()
        wanted = sorted(set(page_numbers))
        client = self._client_factory(self._endpoint, self._api_key)

        async def analyse() -> Any:  # noqa: ANN401 - the SDK's AnalyzeResult
            poller = await client.begin_analyze_document(self.MODEL, document=pdf, pages=page_spec(wanted))
            return await poller.result()

        try:
            async with client:
                # One deadline for the submission and the wait for the result.
                analysis = await asyncio.wait_for(analyse(), timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            raise OcrBackendError("Azure Document Intelligence did not answer in time") from exc
        except Exception as exc:
            raise OcrBackendError("Azure Document Intelligence could not read the document") from exc
        pages = [page_from_analysis(p) for p in analysis.pages or [] if int(p.page_number) in wanted]
        read = {p.page_number for p in pages}
        return OcrResult(self.identity, tuple(pages), tuple(n for n in wanted if n not in read))
