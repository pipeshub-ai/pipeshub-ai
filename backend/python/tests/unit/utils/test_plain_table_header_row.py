"""A document table indexed without the model in a Private mode: the header row names every data row's columns and
is not itself a row of the index.

Without the model the converter cannot ask which row is the header, so every row, the header included, was written
as ``Column_1: …, Column_2: …``: the header became a block of its own that retrieval returned and the model cited,
and no data row carried the column names. Where the org's AI mode turns table summaries off, the first row is the
header (as the CSV, Excel and pdfplumber plain paths already read it). Cloud, and a deployment with no model set up,
are unchanged.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest
from docling_core.types.doc.document import DoclingDocument

from app.core.org_context import for_org
from app.models.blocks import BlockType, GroupType
from app.modules.parsers.html_parser.docling_html_parser import DoclingHtmlParser
from app.modules.parsers.pdf.docling_processor import DoclingProcessor
from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

ORG = "org-1"
_HTML = b"""<html><body><table>
<tr><th>Region</th><th>Q3 FY2026 revenue (EUR m)</th></tr>
<tr><td>UK &amp; Ireland</td><td>2.88</td></tr>
<tr><td>Nordics</td><td>1.40</td></tr></table></body></html>"""


@pytest.fixture(autouse=True)
def _fresh_docling_converter():  # noqa: ANN202
    from app.modules.parsers.pdf import docling_processor

    docling_processor._get_converter.cache_clear()
    yield
    docling_processor._get_converter.cache_clear()


async def _rows_and_headers(mode: str | None) -> tuple[list[str], list[str]]:
    if mode is not None:
        use_gate(FakeAiConfig(mode))
    log = logging.getLogger("plain-table-header")
    parsed = await DoclingHtmlParser(log, None).parse(_HTML, "t.html")
    doc = DoclingDocument.model_validate_json(parsed.raw_document)
    # No model is set up: the cloud path's plain text, and the only path a Private mode allows.
    with patch("app.utils.converters.docling_doc_to_blocks.indexing_llm_or_none", AsyncMock(return_value=None)), \
         for_org(ORG, job="test"):
        container = await DoclingProcessor(logger=log, config=None).create_blocks(doc)
    rows = [b.data["row_natural_language_text"] for b in container.blocks if b.type == BlockType.TABLE_ROW]
    [table] = [g for g in container.block_groups if g.type == GroupType.TABLE]
    return rows, list(table.data["column_headers"] or [])


async def test_in_cpu_the_header_row_names_the_columns_and_is_no_block() -> None:
    rows, headers = await _rows_and_headers("cpu")
    assert headers == ["Region", "Q3 FY2026 revenue (EUR m)"]
    assert len(rows) == 2
    assert all(r.startswith("Region: ") for r in rows)
    assert "Q3 FY2026 revenue (EUR m): 2.88" in rows[0]
    assert not any("Column_" in r for r in rows)


@pytest.mark.parametrize("mode", [None, "cloud"], ids=["no-gate", "cloud"])
async def test_cloud_without_a_model_reads_the_table_as_today(mode: str | None) -> None:
    rows, _ = await _rows_and_headers(mode)
    assert len(rows) == 3
    assert rows[0].startswith("Column_1: Region")
