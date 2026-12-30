"""Every common file type, through the real record handler with the org in cpu mode, ends in a final status with the
right reason, and a spreadsheet's values are read under the right labels.

The samples are built in ``file_matrix``. Not here, because this handler has no OCR route or real download: scanned,
mixed and sparse PDFs and pictures (the cpu OCR chain reads them) and zero-byte files (refused by the download); the live journey
in the hand-off covers them.
"""

from __future__ import annotations

import pytest

from app.utils.user_errors import binary_text_file, unsupported_file_type

from .file_matrix import SAMPLES
from .file_matrix_run import TERMINAL, run

pytestmark = pytest.mark.timeout(240)

# case -> (final status, rows that must be read exactly as written (all of them when the tuple ends with ...))
EXPECTED: dict[str, tuple[str, tuple[str, ...]]] = {
    "xlsx-multi-sheet": ("COMPLETED", (
        "Name: Asha Rao, City: Pune, Amount: 1200", "Sku: K5, Product: Kelpie K5, Price: 1200", "Region: EU, Manager: Ines",
    )),
    "xlsx-wide-200": ("COMPLETED", ()),
    "xlsx-merged": ("COMPLETED", ("Team: Platform, Member: Ben, Hours: 9",)),
    "xlsx-formulas": ("COMPLETED", ("Item: Nuts, Qty: 0, Unit: 3, Total: 0, Per unit: #DIV/0!",)),
    "xlsx-formats": ("COMPLETED", ("Invoice: INV-1, Date: 2024-03-15, Amount: 1234.5, Discount: 12.5%",)),
    "xlsx-hidden-empty-sheets": ("COMPLETED", ("Name: Ben Ode, City: Lagos, Amount: 850",)),
    "xlsx-title-rows": ("COMPLETED", (
        "Region: EU, Quarter: Q1, Revenue: 1000", "Region: US, Quarter: Q1, Revenue: 2000",
        "Region: APAC, Quarter: Q2, Revenue: 1500", ...,
    )),
    "xlsx-two-row-header": ("COMPLETED", (
        "Department: Sales, 2023 Budget: 100, 2023 Actual: 90, 2024 Budget: 120, 2024 Actual: 130",
        "Department: Support, 2023 Budget: 50, 2023 Actual: 55, 2024 Budget: 60, 2024 Actual: 58", ...,
    )),
    "xlsx-key-value": ("COMPLETED", (
        "Company: Acme Pumps Ltd", "Founded: 1999", "Headquarters: Pune", "Employees: 420", "CEO: Asha Rao", ...,
    )),
    "xlsx-duplicate-headers": ("COMPLETED", ("Name: Asha, Phone: 111, Name_2: Ben, Phone_2: 222",)),
    "xlsx-leading-blank-rows": ("COMPLETED", ("Name: Asha Rao, City: Pune, Amount: 1200",)),
    "xlsx-image-only": ("EMPTY", ()),
    "xlsx-chart-only": ("COMPLETED", ()),
    "xlsx-password": ("PASSWORD_PROTECTED", ()),
    "xlsx-truncated": ("FAILED", ()),
    "csv-utf8": ("COMPLETED", ("Name: José Müller, City: São Paulo, Note: café €5",)),
    "csv-utf8-bom": ("COMPLETED", ("Name: José Müller, City: São Paulo, Note: café €5",)),
    "csv-utf16": ("COMPLETED", ("Name: José Müller, City: São Paulo, Note: café €5",)),
    "csv-cp1252": ("COMPLETED", ("Name: José Müller, City: São Paulo, Note: café €5",)),
    "csv-latin1": ("COMPLETED", ("Name: Zoë Ñúñez, City: Málaga, Note: naïve résumé",)),
    "csv-semicolon": ("COMPLETED", ("Name: Asha Rao, City: Pune, Amount: 1200", "Name: Chen Li, City: Xian, Amount: 430")),
    "tsv-tab": ("COMPLETED", ("Name: Ben Ode, City: Lagos, Amount: 850",)),
    "csv-quoted-newlines": ("COMPLETED", ("Id: 1, Comment: first line\nsecond line", 'Id: 2, Comment: says "hi", then leaves')),
    "csv-ragged": ("COMPLETED", ("Name: Asha, City: Pune, Amount: 1200, Column_4: extra",)),
    "csv-header-only": ("COMPLETED", ()),
    "csv-hindi": ("COMPLETED", ("नाम: आशा राव, शहर: पुणे, राशि: 1200",)),
    "ods": ("FILE_TYPE_NOT_SUPPORTED", ()),
    "docx-tables-images-tracked": ("COMPLETED", ()),
    "pptx": ("COMPLETED", ()),
    "txt": ("COMPLETED", ()),
    "md": ("COMPLETED", ()),
    "html": ("COMPLETED", ()),
    "json": ("COMPLETED", ()),
    # Read by the image route: with no multimodal model configured here, it waits for one.
    "tiff-multipage": ("ENABLE_MULTIMODAL_MODELS", ()),
    "pdf-text": ("COMPLETED", ()),
    "pdf-encrypted": ("PASSWORD_PROTECTED", ()),
    "pdf-corrupt": ("FAILED", ()),
    "pdf-named-xlsx": ("FAILED", ()),
    "xlsx-named-csv": ("FAILED", ()),
    "docx-named-pdf": ("FAILED", ()),
}
REASONS = {
    "xlsx-named-csv": binary_text_file("csv"),
    "ods": unsupported_file_type("ods"),
}
TEXT = {
    "docx-tables-images-tracked": ("Station 14 was serviced in March.", "Part: Impeller, Cost: 420", "Ines Ortega"),
    "pptx": ("Ship pump telemetry in Q3",),
    "txt": ("Cost 420 EUR.",),
    "pdf-text": ("Page 2 pump station 2 serviced",),
}

# a tracked deletion is not the document's text
NOT_TEXT = {"docx-tables-images-tracked": ("Owen Park",)}


def test_every_sample_has_an_expectation() -> None:
    # PNG and JPEG go to the local OCR provider in cpu mode: tests/unit/modules/ocr/test_images.py and the live run.
    live_only = {
        "pdf-scanned", "pdf-mixed", "pdf-sparse-text", "zero-byte-xlsx", "zero-byte-pdf", "csv-empty", "png", "jpg",
    }
    assert set(SAMPLES) - live_only == set(EXPECTED)


@pytest.mark.parametrize("case", sorted(EXPECTED))
async def test_each_file_type_ends_in_its_final_status_with_its_values(case: str) -> None:
    ext, mime, content = SAMPLES[case]()
    status, rows = EXPECTED[case]

    out = await run(ext, mime, content)

    assert out["status"] in TERMINAL
    assert out["status"] == status
    if status in {"FAILED", "PASSWORD_PROTECTED", "FILE_TYPE_NOT_SUPPORTED"}:
        assert out["reason"]
    if case in REASONS:
        assert out["reason"] == REASONS[case]
    if rows and rows[-1] is ...:
        assert out["rows"] == list(rows[:-1])
    else:
        assert set(rows) <= set(out["rows"]), out["rows"]
    for text in TEXT.get(case, ()):
        assert text in out["text"]
    for text in NOT_TEXT.get(case, ()):
        assert text not in out["text"]
