"""The interface every OCR backend implements, and the errors a backend or the selection raises."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from app.ai_mode.funnel import ModelNotLocalError
from app.exceptions.indexing_exceptions import IndexingError, OcrRefusedError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.modules.ocr.result import OcrIdentity, OcrResult

OCR_MODEL_NOT_LOCAL: Final = (
    "This workspace runs in a private AI mode, and the model set up to read scanned pages is not on this network, "
    "so no page was sent to it. Set up a vision model on this network, or remove the model that is not local."
)

OCR_ENDPOINT_NOT_LOCAL: Final = (
    "This workspace runs in a private AI mode, and the Azure Document Intelligence endpoint set up for OCR is not on this "
    "network, so no page was sent to it. Set up a Document Intelligence container on this network, or an OCR model "
    "that runs here."
)


@runtime_checkable
class OcrProvider(Protocol):
    """Reads pages of a PDF. Implementations never write the PDF and never log page text."""

    @property
    def identity(self) -> OcrIdentity: ...

    async def recognize(
        self, pdf: bytes, page_numbers: Sequence[int], *, timeout_s: float, script: str | None = None
    ) -> OcrResult:
        """Read the 1-based ``page_numbers`` of ``pdf``. A page that could not be read in time is listed in
        ``failed_pages``; a backend that cannot run at all raises ``OcrBackendError``. ``script`` is the dominant
        script of the document's own text layer ("LATIN", "CJK", ...) when it has one; a backend may ignore it."""
        ...


class OcrBackendError(IndexingError):
    """The backend could not read the document (an engine that crashed, an endpoint that did not answer).

    Not a fact about the file: an ordinary counted retry, like any ``IndexingError`` that is not a
    ``DocumentProcessingError``.
    """


class OcrModelNotLocalError(ModelNotLocalError):
    """In a private AI mode the only vision model set up for OCR sends requests off this network: refused before
    anything was sent. The model funnel's refusal (a ``DocumentProcessingError``), so terminal for the record until
    an admin changes the model, like a missing model."""

    def __init__(self, doc_id: str | None = None) -> None:
        super().__init__(OCR_MODEL_NOT_LOCAL)
        self.doc_id = self.record_id = doc_id


class OcrEndpointNotLocalError(OcrRefusedError):
    """In a private AI mode the OCR service set up for the org is not on this network: refused before anything was sent.
    Final for the record until an admin changes the entry or the mode, and stored with that reason on every route."""

    def __init__(self) -> None:
        super().__init__(OCR_ENDPOINT_NOT_LOCAL, user_reason=OCR_ENDPOINT_NOT_LOCAL)
