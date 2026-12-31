from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
import uuid
from collections import Counter
from datetime import timedelta
from io import BytesIO
from typing import TYPE_CHECKING, List, Optional, Tuple, TypeVar

from app.core.org_context import bound_org_id
from app.models.blocks import (
    Block,
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    BlockSubType,
    BlockType,
    CitationMetadata,
    DataFormat,
    GroupType,
    ImageMetadata,
    ListMetadata,
    Point,
    TableMetadata,
)
from app.modules.parsers import parse_pool
from app.modules.parsers.pdf.layout_pages import (
    ParsedPageData,
    parse_pdf_layout,
    parse_pdf_layout_file,
)
from app.modules.parsers.pdf.opencv_layout_analyzer import (
    LayoutRegion,
    LayoutRegionType,
)
from app.modules.parsers.pdf.page_ocr import PdfPagesParsed, plan_page_ocr
from app.services.messaging.config import messaging_env
from app.services.paid_cache.access import remember_cache
from app.services.paid_calls.accessors import indexing_table_model
from app.services.paid_calls.interface import PaidCallsError
from app.services.paid_calls.tripwire import PaidCallOutsideCore
from app.services.resource_governor.kinds import ParseKind
from app.utils.error_class import error_text, log_failure
from app.utils.indexing_helpers import generate_simple_row_text, unique_column_keys
from app.utils.indexing_metrics import track_indexing_enrichment
from app.utils.jwt import SERVICE_TOKEN_TTL
from app.utils.register_diagram import apply_register_pairs, register_pairs
from app.utils.spool import SpoolHandle
from app.utils.table_enrichment import (
    TableEnrichmentResult,
    enrich_table_grid,
    enrich_tables,
    normalize_grid,
    tables_without_model,
)
from app.utils.table_row_memory import with_row_digest

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.config.configuration_service import ConfigurationService


_NUMBERED_LIST_ITEM_RE = re.compile(
    r"^\s*(?:\(\s*\d+\s*\)|\d+[.)])\s+\S",
)

# A heading: one short line set apart from body text by weight or size.
_HEADING_MAX_CHARS = 160
_HEADING_SIZE_RATIO = 1.15

# Page numbers and running headers/footers. Docling keeps them out of the document
# body, so they never become blocks; left in, a page number sits between every pair
# of pages and a short repeated line ("3M Company") is indexed once per page.
_MARGIN_BAND = 0.08
_RUNNING_MAX_CHARS = 80
_RUNNING_REPEATS = 3
# A repeated line must also span this share of pages: a title continued over two or
# three pages ("Consolidated Balance Sheets (continued)") is content, not furniture.
_RUNNING_PAGE_SHARE = 0.2
_PAGE_NUMBER_RE = re.compile(r"^(?:page\s+)?[-–—]?\s*\d{1,4}\s*[-–—]?(?:\s+of\s+\d{1,4})?$", re.IGNORECASE)
# A lone number off the margins is a page number only when at least this many pages
# share its offset from the page index; otherwise it is a diagram label, a list item
# number or a contents entry.
_PAGE_SEQUENCE_PAGES = 3


def body_font_size(regions: list[LayoutRegion]) -> float:
    """The median size of text regions: what an unremarkable line looks like."""
    sizes = sorted(
        r.font_size for r in regions if r.type == LayoutRegionType.TEXT and r.font_size > 0
    )
    return sizes[len(sizes) // 2] if sizes else 0.0


def is_heading(region: LayoutRegion, body_size: float) -> bool:
    text = region.text.strip()
    if not text or len(text) > _HEADING_MAX_CHARS or "\n" in text:
        return False
    larger = body_size > 0 and region.font_size >= body_size * _HEADING_SIZE_RATIO
    return region.is_bold or larger


def set_heading_levels(headings: list[tuple[Block, float]]) -> None:
    """Level each heading by its font size among the document's headings: the largest is 1, the next 2, up to 6.

    A PDF names no heading levels; size is what sets a chapter title above a section title.
    """
    sizes = sorted({round(size, 1) for _, size in headings}, reverse=True)
    for block, size in headings:
        block.heading_level = min(sizes.index(round(size, 1)) + 1, 6)


def running_noise(pages: list[ParsedPageData]) -> set[int]:
    """``id(region)`` of page numbers and of short lines repeated in the top or
    bottom margin of many pages."""
    candidates = []
    for pd in pages:
        texts = [r for r in pd.regions if r.type == LayoutRegionType.TEXT and (r.text or "").strip()]
        for region in texts:
            text = region.text.strip()
            if len(text) > _RUNNING_MAX_CHARS:
                continue
            # A page number follows the page's last line, wherever that falls
            # (3M_2022_10K p.49 prints "49" a third of the way down a short page).
            # OCR text has no position of its own, so only the edge rule can mark it.
            in_margin = not region.from_ocr and (
                region.bbox[1] <= pd.height * _MARGIN_BAND or region.bbox[3] >= pd.height * (1 - _MARGIN_BAND)
            )
            at_edge = (region is texts[0] or region is texts[-1]) and _PAGE_NUMBER_RE.match(text)
            if in_margin or at_edge:
                norm = re.sub(r"\d+", "#", " ".join(text.lower().split()))
                candidates.append((region, text, norm, in_margin, pd.page_number))
    repeats = Counter(norm for _, _, norm, in_margin, _ in candidates if in_margin)
    needed = max(_RUNNING_REPEATS, len(pages) * _RUNNING_PAGE_SHARE)
    offsets = Counter(
        _page_offset(text, page) for _, text, _, _, page in candidates if _PAGE_NUMBER_RE.match(text)
    )
    # The first copy of a running line stays: a footer's "Data Last Update" or a
    # filing's "Date Filed" is often stated nowhere else in the document.
    first_copy = {}
    for region, _, norm, in_margin, _ in candidates:
        if in_margin:
            first_copy.setdefault(norm, region)
    return {
        id(region)
        for region, text, norm, in_margin, page in candidates
        if (in_margin and repeats[norm] >= needed and first_copy[norm] is not region)
        or (
            _PAGE_NUMBER_RE.match(text)
            and (in_margin or offsets[_page_offset(text, page)] >= _PAGE_SEQUENCE_PAGES)
        )
    }


def _page_offset(text: str, page_number: int) -> int:
    match = re.search(r"\d+", text)
    return int(match.group()) - page_number if match else 0


def _normalize_bbox_to_points(
    bbox: Tuple[float, float, float, float],
    page_width: float,
    page_height: float,
) -> List[Point]:
    x0, y0, x1, y1 = bbox
    return [
        Point(x=x0 / page_width, y=y0 / page_height),
        Point(x=x1 / page_width, y=y0 / page_height),
        Point(x=x1 / page_width, y=y1 / page_height),
        Point(x=x0 / page_width, y=y1 / page_height),
    ]


T = TypeVar("T")

# A table row costs ~30 us to turn into a block, so this many rows is ~60 ms: below
# it the thread hop costs more than it saves.
_TABLE_OFFLOAD_MIN_ROWS = 2000


async def _run_sized(fn: Callable[..., T], n_rows: int, *args: object) -> T:
    """Run ``fn(*args)`` in a thread for a big table, inline for a small one."""
    if n_rows >= _TABLE_OFFLOAD_MIN_ROWS:
        return await asyncio.to_thread(fn, *args)
    return fn(*args)


def _plain_row_texts(raw_headers: list[str], data_rows: list[list]) -> list[str]:
    """``column: value`` text for each row, with the first row's cells as column names."""
    texts: list[str] = []
    keys_by_width: dict[int, list[str]] = {}
    for row in data_rows:
        keys = keys_by_width.get(len(row))
        if keys is None:
            keys = keys_by_width[len(row)] = unique_column_keys(raw_headers, len(row))
        row_dict = {
            keys[i]: (cell.get("text", "") if isinstance(cell, dict) else str(cell or ""))
            for i, cell in enumerate(row)
        }
        texts.append(generate_simple_row_text(row_dict))
    return texts


def _table_row_blocks(
    row_texts: list[str],
    first_index: int,
    parent_index: int,
    citation: CitationMetadata,
    row_digests: Sequence[Optional[str]] = (),
    row_citations: Sequence[Optional[CitationMetadata]] = (),
) -> list[Block]:
    """One TABLE_ROW block per non-empty row text, indexed from ``first_index``, with the row's digest when it has one.

    ``row_citations[i]`` is row i's own box; a row without one cites the whole table (``citation``).
    """
    out: list[Block] = []
    for i, row_text in enumerate(row_texts):
        if not row_text:
            continue
        out.append(
            Block(
                id=str(uuid.uuid4()),
                index=first_index + len(out),
                type=BlockType.TABLE_ROW,
                format=DataFormat.JSON,
                comments=[],
                parent_index=parent_index,
                data=with_row_digest({
                    "row_natural_language_text": row_text,
                    "row_number": i + 1,
                }, row_digests, i),
                citation_metadata=(row_citations[i] if i < len(row_citations) else None) or citation,
            )
        )
    return out


class PDFPlumberOpenCVProcessor:
    """PDF parser combining pdfplumber with OpenCV layout analysis (opencv_layout_analyzer).

    Uses pdfplumber for rasterization and table detection plus OpenCV segmentation for
    regions. No ML models required.
    """

    def __init__(
        self,
        logger: logging.Logger,
        config: ConfigurationService,
    ) -> None:
        self.logger = logger
        self.config = config

    async def parse_document(
        self,
        doc_name: str,
        content: bytes | BytesIO | SpoolHandle,
        *,
        table_model: bool = False,
        record_id: str | None = None,
    ) -> List[ParsedPageData]:
        """Parse the layout of a PDF.

        ``table_model=True`` (the record-indexing callers) lets the structure-model shadow run collect its jobs while
        the layout is parsed and start after the parse has returned; it changes nothing in the result. ``record_id``
        names the record in that run's log lines; ``None`` means unknown.
        """
        if isinstance(content, SpoolHandle):
            # The job carries the path and the worker opens the record's file: no copy of it in this process or in
            # the job. The caller keeps the handle until this returns (the handler releases it after the parse).
            layout_fn, source, size = parse_pdf_layout_file, content.path, content.size
        else:
            stream = content if isinstance(content, BytesIO) else BytesIO(content)
            stream.seek(0)
            pdf_bytes = stream.read()
            layout_fn, source, size = parse_pdf_layout, pdf_bytes, len(pdf_bytes)

        # /table-structure admits only the parse service token for an org: a parse outside any org does no model work.
        # Hybrid mode's worker sends the token minted here; the shadow run mints its own when it starts, after the parse.
        table_model = table_model and bool(bound_org_id())
        coordinator, admission, request_id = self._shadow_admit(record_id, table_model=table_model)
        parse_started = time.monotonic()
        model_cfg = await self._hybrid_cfg(record_id, request_id, table_model=table_model)
        if model_cfg is not None:
            table_args: tuple = (None, model_cfg)
        elif admission is not None:
            table_args = (admission.spool_dir,)
        else:
            table_args = ()
        # The worker may run as long as the PDF record it parses for.
        try:
            pages_data = await parse_pool.submit(
                layout_fn,
                source,
                *table_args,
                label=doc_name,
                size=size,
                timeout=messaging_env.pdf_record_processing_timeout,
                kind=ParseKind.PDF_LAYOUT,
            )
        except BaseException:
            if admission is not None:
                coordinator.abandon(admission)
            raise
        if admission is not None:
            try:
                coordinator.start(admission, record_id, request_id, time.monotonic() - parse_started, config_service=self.config)
            except Exception:
                coordinator.abandon(admission)
        for pd in pages_data:
            self.logger.debug(
                f"Page {pd.page_number}: detected {len(pd.regions)} layout regions"
            )
        self._log_table_hybrid(pages_data)
        return pages_data

    async def _hybrid_cfg(self, record_id: str | None, request_id: str | None, *, table_model: bool):  # noqa: ANN202
        """The worker's configuration for ``PDF_TABLE_EXTRACTION=hybrid``, or ``None``: the mode is off, the caller is not a
        record-indexing one, the service is known to be unavailable, or no parse service token could be minted (the
        parse is then the evidence result). The token is minted here, just before the parse, and lives as long as the
        record may: the worker stops sending at its cutoff, inside the record's budget."""
        if not table_model or not record_id:
            return None
        try:
            from app.modules.parsers.pdf import table_hybrid_emit
            from app.modules.parsers.pdf.table_hybrid_client import (
                service_url,
                table_structure_token,
            )
            from app.modules.parsers.pdf.table_hybrid_flow import get_coordinator

            if not table_hybrid_emit.hybrid_active() or get_coordinator()._latched() is not None:
                return None
            if request_id is None:
                from app.utils.request_context import current_display_id

                request_id = current_display_id()
            record_timeout_s = messaging_env.pdf_record_processing_timeout
            ttl = timedelta(seconds=max(SERVICE_TOKEN_TTL.total_seconds(), record_timeout_s))
            token = await table_structure_token(self.config, ttl)
            return table_hybrid_emit.make_cfg(record_id, request_id, service_url(), record_timeout_s=record_timeout_s, token=token)
        except Exception:
            self.logger.warning("table hybrid emit: not started", exc_info=True)
            return None

    def _shadow_admit(self, record_id: str | None, *, table_model: bool):  # noqa: ANN202
        """(coordinator, admission, request id) for the structure-model shadow run, decided before the parse; all
        ``None`` when the run is off, not asked for, or this document is not shadowed."""
        if not table_model:
            return None, None, None
        try:
            from app.modules.parsers.pdf.table_hybrid_flow import (
                get_coordinator,
                shadow_active,
            )
            from app.utils.request_context import current_display_id

            if not shadow_active():
                return None, None, None
            request_id = current_display_id()
            request_id = None if request_id in ("", "-") else request_id  # unknown is null, not a dash
            coordinator = get_coordinator()
            return coordinator, coordinator.admit(record_id, request_id), request_id
        except Exception as e:
            # an admission error can name the spool or the document's path
            log_failure(self.logger, "table_hybrid.not_started", e, level=logging.WARNING, include_error_text=False)
            return None, None, None

    def _log_table_hybrid(self, pages_data: list[ParsedPageData]) -> None:
        """Shadow mode only: one line per document with the routed share and the reasons (no cell text)."""
        reports = [r.table_hybrid for pd in pages_data for r in pd.regions if r.type == LayoutRegionType.TABLE and r.table_hybrid]
        if not reports:
            return
        reasons: dict[str, int] = {}
        for rep in reports:
            for reason in rep.get("reasons", []):
                reasons[reason] = reasons.get(reason, 0) + 1
        self.logger.info(
            "table hybrid shadow: tables=%d would_route=%d q_unknown=%d reasons=%s",
            len(reports), sum(1 for r in reports if r.get("would_route")), sum(1 for r in reports if r.get("q") is None), dict(sorted(reasons.items())),
        )

    async def parse_document_with_page_ocr(
        self, doc_name: str, content: bytes | BytesIO | SpoolHandle, *, private_ocr_done: bool = False,
        table_model: bool = False, record_id: str | None = None,
    ) -> PdfPagesParsed:
        """``parse_document``, then the pages without a text layer read by OCR: the one place that does both.

        Looking for those pages comes first, and the AI settings are read only when there are some, so a text PDF
        pays almost nothing and an unreadable settings store stops the record before the layout parse.
        ``table_model`` and ``record_id`` are passed to ``parse_document``.
        """
        if isinstance(content, BytesIO):
            content.seek(0)
            content = content.read()
        plan = await plan_page_ocr(content, self.config, self.logger, private_ocr_done=private_ocr_done)
        pages = await self.parse_document(doc_name, content, table_model=table_model, record_id=record_id)
        return await plan.apply(content, pages)

    async def create_blocks(
        self,
        parsed_data: List[ParsedPageData],
        page_number: Optional[int] = None,
        skip_llm_enrichment: bool = False,
    ) -> BlocksContainer:
        blocks: List[Block] = []
        block_groups: List[BlockGroup] = []

        pages = [
            pd for pd in parsed_data if page_number is None or pd.page_number == page_number
        ]

        # Pre-pass: collect every table region in walk order (grid extraction is pure
        # CPU/pdfplumber work), enrich them all concurrently, then build blocks below in
        # the same order as before - append order, and every index=len(blocks)
        # assignment, is unaffected by when the enrichment itself finished.
        table_regions: List[LayoutRegion] = []
        if not skip_llm_enrichment:
            for pd in pages:
                for region in pd.regions:
                    if region.type == LayoutRegionType.TABLE and region.table_grid:
                        table_regions.append(region)
        if table_regions and await tables_without_model(None):
            # The org's AI mode turns table summaries off: plain rows, no model built.
            skip_llm_enrichment = True
            table_regions = []

        table_enrichments: dict[int, TableEnrichmentResult] = {}
        if table_regions:
            with track_indexing_enrichment(self.logger, label="pdfplumber"):
                try:
                    llm = await indexing_table_model(self.config)
                except (PaidCallsError, PaidCallOutsideCore):
                    # An error of the paid-call interface is not "no model": the record is requeued or refused, never indexed plain.
                    raise
                except Exception as e:
                    # Without an LLM the tables still index as plain rows; failing the
                    # parse would send the whole document to OCR, which needs one too.
                    self.logger.warning("No indexing LLM for table enrichment, keeping plain rows: %s", error_text(e))
                    skip_llm_enrichment = True
                else:
                    # The table calls reach the paid-result cache through the ambient cache, as on the Docling path.
                    remember_cache(self.config, self.logger)
                    results = await enrich_tables(
                        llm,
                        [region.table_grid for region in table_regions],
                        logger=self.logger,
                    )
                    table_enrichments = dict(zip((id(r) for r in table_regions), results))

        body_size = body_font_size([r for pd in pages for r in pd.regions])
        noise = running_noise(pages)
        headings: list[tuple[Block, float]] = []
        for pd in pages:

            for region in pd.regions:
                if id(region) in noise:
                    continue
                # A table with no cell grid builds no group; its text goes out as a text block instead.
                if region.type == LayoutRegionType.TABLE and region.table_grid:
                    await self._build_table_group(
                        region,
                        pd,
                        blocks,
                        block_groups,
                        skip_llm_enrichment=skip_llm_enrichment,
                        enrichment=table_enrichments.get(id(region)),
                    )
                elif region.type == LayoutRegionType.IMAGE:
                    self._build_image_block(region, pd, blocks)
                    # Text-layer words inside the picture (chart labels and values)
                    # would otherwise exist only as pixels.
                    if region.text and region.text.strip():
                        self._build_text_block(region, pd, blocks)
                elif region.type == LayoutRegionType.LIST:
                    self._build_list_group(region, pd, blocks, block_groups)
                else:
                    heading = region.heading or is_heading(region, body_size)
                    block = self._build_text_block(region, pd, blocks, BlockSubType.HEADING if heading else None)
                    if heading and block is not None:
                        headings.append((block, region.font_size or 0.0))

        set_heading_levels(headings)
        return BlocksContainer(blocks=blocks, block_groups=block_groups)

    def _make_citation(
        self, bbox: Tuple[float, float, float, float], page_data: ParsedPageData
    ) -> CitationMetadata:
        points = _normalize_bbox_to_points(bbox, page_data.width, page_data.height)
        return CitationMetadata(
            page_number=page_data.page_number,
            bounding_boxes=points,
        )

    def _row_citations(
        self,
        region: LayoutRegion,
        page_data: ParsedPageData,
        header_rows: int,
        first_rows: Optional[dict[int, int]] = None,
    ) -> list[Optional[CitationMetadata]]:
        """A citation per data row (grid row ``header_rows + i``): the table's width, the row's height.

        ``first_rows`` maps a grid row to an earlier row its box starts at (a register field row and its bit labels).
        Empty when the region has no row spans that line up with its grid; a row whose
        span falls outside the table gets None. Either way that row cites the whole table.
        """
        spans = region.table_row_spans
        if not spans or not region.table_grid or len(spans) != len(region.table_grid):
            return []
        x0, y0, x1, y1 = region.bbox
        out: list[Optional[CitationMetadata]] = []
        first_rows = first_rows or {}
        for g in range(header_rows, len(spans)):
            top, bottom = max(spans[first_rows.get(g, g)][0], y0), min(spans[g][1], y1)
            out.append(self._make_citation((x0, top, x1, bottom), page_data) if top < bottom else None)
        return out

    def _build_text_block(
        self,
        region: LayoutRegion,
        page_data: ParsedPageData,
        blocks: List[Block],
        sub_type: Optional[BlockSubType] = None,
    ) -> Block:
        block = Block(
            id=str(uuid.uuid4()),
            index=len(blocks),
            type=BlockType.TEXT,
            sub_type=sub_type,
            format=DataFormat.TXT,
            data=region.text,
            comments=[],
            citation_metadata=self._make_citation(region.bbox, page_data),
        )
        blocks.append(block)
        return block

    def _build_image_block(
        self,
        region: LayoutRegion,
        page_data: ParsedPageData,
        blocks: List[Block],
    ) -> Optional[Block]:
        if not region.image_data:
            return None

        mime = f"image/{region.image_ext}"
        b64 = base64.b64encode(region.image_data).decode("utf-8")
        data_uri = f"data:{mime};base64,{b64}"

        block = Block(
            id=str(uuid.uuid4()),
            index=len(blocks),
            type=BlockType.IMAGE,
            format=DataFormat.BASE64,
            data={"uri": data_uri},
            comments=[],
            citation_metadata=self._make_citation(region.bbox, page_data),
            image_metadata=ImageMetadata(
                captions=[region.caption] if region.caption else [],
                image_format=region.image_ext,
                image_size={
                    "width": int(region.bbox[2] - region.bbox[0]),
                    "height": int(region.bbox[3] - region.bbox[1]),
                },
            ),
        )
        blocks.append(block)
        return block

    async def _build_table_group(
        self,
        region: LayoutRegion,
        page_data: ParsedPageData,
        blocks: List[Block],
        block_groups: List[BlockGroup],
        skip_llm_enrichment: bool = False,
        enrichment: Optional[TableEnrichmentResult] = None,
    ) -> Optional[BlockGroup]:
        grid = region.table_grid
        if not grid or len(grid) == 0:
            return None

        if skip_llm_enrichment:
            table_summary = ""
            column_headers: List[str] = []
            # Derive headers from the first row if it looks like a header row
            first_row = grid[0] if grid else []
            raw_headers = [
                (cell.get("text", "") if isinstance(cell, dict) else str(cell or ""))
                for cell in first_row
            ]
            data_rows = grid[1:] if grid else []
            table_rows_text = await _run_sized(
                _plain_row_texts, len(data_rows), raw_headers, data_rows
            )
            row_digests: list[Optional[str]] = []
            header_rows = 1
        else:
            if enrichment is None:
                # The pre-pass and this walk are meant to visit the same table
                # regions; a miss means they drifted apart. Enrich inline so
                # correctness never depends on the two walks staying in sync.
                self.logger.warning("Table missed pre-enrichment; enriching inline")
                llm = await indexing_table_model(self.config)
                remember_cache(self.config, self.logger)
                # Outside the pre-pass's row budget: summary and headers only.
                enrichment = await enrich_table_grid(
                    llm, grid, logger=self.logger, describe_rows=False
                )

            table_summary = enrichment.summary
            column_headers = enrichment.headers
            table_rows_text = enrichment.descriptions
            row_digests = enrichment.row_digests
            header_rows = enrichment.header_row_count

        pairs = register_pairs(normalize_grid(grid))
        table_rows_text = apply_register_pairs(table_rows_text, header_rows, pairs)

        num_rows = len(grid)
        num_cols = len(grid[0]) if grid else 0
        num_cells = num_rows * num_cols if num_cols else None

        citation = self._make_citation(region.bbox, page_data)

        bg = BlockGroup(
            id=str(uuid.uuid4()),
            index=len(block_groups),
            type=GroupType.TABLE,
            table_metadata=TableMetadata(
                num_of_rows=num_rows,
                num_of_cols=num_cols,
                num_of_cells=num_cells,
                has_header=bool(column_headers),
                column_names=column_headers or None,
            ),
            data={
                "table_summary": table_summary,
                "column_headers": column_headers,
            },
            format=DataFormat.JSON,
            citation_metadata=citation,
        )

        row_citations = self._row_citations(
            region, page_data, header_rows, {field: label for field, (label, _) in pairs.items()}
        )
        row_blocks = await _run_sized(
            _table_row_blocks, len(table_rows_text), table_rows_text, len(blocks), bg.index, citation, row_digests,
            row_citations,
        )
        row_indices = [b.index for b in row_blocks]
        blocks.extend(row_blocks)

        bg.children = BlockGroupChildren.from_indices(block_indices=row_indices)
        block_groups.append(bg)
        return bg

    def _build_list_group(
        self,
        region: LayoutRegion,
        page_data: ParsedPageData,
        blocks: List[Block],
        block_groups: List[BlockGroup],
    ) -> BlockGroup:
        group_type = GroupType.LIST

        bg = BlockGroup(
            id=str(uuid.uuid4()),
            index=len(block_groups),
            type=group_type,
            citation_metadata=self._make_citation(region.bbox, page_data),
            list_metadata=ListMetadata(
                item_count=len(region.list_items),
            ),
        )

        item_indices: List[int] = []
        for item_text in region.list_items:
            idx = len(blocks)
            block = Block(
                id=str(uuid.uuid4()),
                index=idx,
                type=BlockType.TEXT,
                sub_type=BlockSubType.LIST_ITEM,
                format=DataFormat.TXT,
                data=item_text,
                comments=[],
                parent_index=bg.index,
                citation_metadata=self._make_citation(region.bbox, page_data),
            )
            blocks.append(block)
            item_indices.append(idx)

        bg.children = BlockGroupChildren.from_indices(block_indices=item_indices)
        block_groups.append(bg)
        return bg

    async def load_document(
        self,
        doc_name: str,
        content: bytes | BytesIO,
        page_number: Optional[int] = None,
    ) -> BlocksContainer:
        parsed = await self.parse_document(doc_name, content)
        return await self.create_blocks(parsed, page_number=page_number)

