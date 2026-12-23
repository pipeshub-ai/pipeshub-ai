from io import BytesIO
from typing import TYPE_CHECKING

from docling_core.types.doc.document import DoclingDocument

from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.utils.lazy_heavy import require_off_loop

if TYPE_CHECKING:
    from docling.document_converter import DocumentConverter, PowerpointFormatOption

    from app.models.blocks import BlocksContainer


def powerpoint_format() -> "PowerpointFormatOption":
    """Docling's PowerPoint reader, with the X values and bubble sizes of a chart it would keep only the Y values of."""
    from docling.backend.mspowerpoint_backend import MsPowerpointDocumentBackend
    from docling.backend.utils.charts import build_chart_table
    from docling.document_converter import PowerpointFormatOption
    from pptx.chart.series import XySeries

    from app.modules.parsers.pptx.chat_presentation import xy_chart_rows

    class PowerpointBackend(MsPowerpointDocumentBackend):
        def _chart_to_table_data(self, chart, plots):  # noqa: ANN001, ANN202 - Docling's own hook
            series = [each for _, plot in plots if plot is not None for each in plot.series]
            if not any(isinstance(each, XySeries) for each in series):
                return super()._chart_to_table_data(chart, plots)
            (corner, *names), *rows = xy_chart_rows(series)
            return build_chart_table(
                [row[0] for row in rows], [(name, [row[i] for row in rows]) for i, name in enumerate(names, 1)], corner,
            )

    return PowerpointFormatOption(backend=PowerpointBackend)


class PPTXParser:
    """Parses PPTX with Docling. The library is imported when the converter is first
    needed, not when the parser is built (see ``app.utils.lazy_heavy``): call the parse
    methods from a worker thread, or after ``await ensure_docling()``."""

    def __init__(self) -> None:
        self._converter: "DocumentConverter | None" = None

    @property
    def converter(self) -> "DocumentConverter":
        if self._converter is None:
            require_off_loop()
            from docling.datamodel.base_models import InputFormat
            from docling.document_converter import DocumentConverter

            self._converter = DocumentConverter(
                allowed_formats=[InputFormat.PPTX], format_options={InputFormat.PPTX: powerpoint_format()},
            )
        return self._converter

    @converter.setter
    def converter(self, value: "DocumentConverter") -> None:
        self._converter = value

    def parse_binary(self, pptx_binary: bytes) -> DoclingDocument:
        """
        Parse PPTX content from binary data.

        Args:
            pptx_binary (bytes): PPTX content as bytes

        Returns:
            Document: Parsed Docling document

        Raises:
            ValueError: If parsing fails
        """
        # Create a BytesIO object from the bytes
        stream = BytesIO(pptx_binary)

        from docling.datamodel.base_models import DocumentStream

        # Create a DocumentStream
        source = DocumentStream(name="presentation.pptx", stream=stream)

        # Convert the document using PPTX format
        result = self.converter.convert(source)

        if result.status.value != "success":
            raise DocumentProcessingError(
                f"Failed to parse PPTX: {result.status}",
                details={"status": str(result.status)},
            )

        return result.document

    def parse_file(self, file_path: str) -> DoclingDocument:
        """
        Parse PPTX content from a file.

        Args:
            file_path (str): Path to the PPTX file

        Returns:
            Document: Parsed Docling document

        Raises:
            ValueError: If parsing fails
        """
        result = self.converter.convert(file_path)

        if result.status.value != "success":
            raise DocumentProcessingError(
                f"Failed to parse PPTX: {result.status}",
                details={"status": str(result.status)},
            )

        return result.document


def mark_slides(container: "BlocksContainer") -> "BlocksContainer":
    """Stamp each block's slide. Docling numbers a deck's pages by slide, 1-based, counting
    empty slides (``test_pptx_slide_numbers.py``), so the page is the slide."""
    for item in (*container.blocks, *container.block_groups):
        meta = item.citation_metadata
        if meta is not None and meta.page_number is not None:
            meta.slide_number = meta.page_number
    return container


def mark_slides_of_deck(doc: DoclingDocument, container: "BlocksContainer") -> "BlocksContainer":
    """``mark_slides`` when Docling read ``doc`` as a deck (every deck reaches it as a PowerPoint file),
    for a path that builds blocks without knowing the record's type."""
    mimetype = getattr(getattr(doc, "origin", None), "mimetype", None) or ""
    return mark_slides(container) if "presentation" in mimetype else container
