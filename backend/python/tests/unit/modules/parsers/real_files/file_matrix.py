"""The file-type matrix: one generated sample per shape a person commonly uploads.

Every sample is built here, deterministically, so a test names exactly what it fed the indexer.
``SAMPLES`` maps a case id to ``(extension, mime, bytes)``. ``large_samples`` builds the big ones
(a 50k-row sheet, a wide sheet, a long PDF) only when asked, because they take seconds to make.
"""

from __future__ import annotations

import io
import zipfile
from datetime import date, datetime
from typing import TYPE_CHECKING

from tests.support.office_samples import encrypted_xlsx

from .samples import make_docx, make_pdf, make_png, make_pptx, make_xlsx

if TYPE_CHECKING:
    from collections.abc import Callable

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSV_MIME = "text/csv"

PEOPLE = [["Name", "City", "Amount"], ["Asha Rao", "Pune", 1200], ["Ben Ode", "Lagos", 850], ["Chen Li", "Xian", 430]]


def _wb_bytes(build: Callable[..., None]) -> bytes:
    import openpyxl

    workbook = openpyxl.Workbook()
    build(workbook)
    buf = io.BytesIO()
    workbook.save(buf)
    return buf.getvalue()


def xlsx_multi_sheet() -> bytes:
    return make_xlsx({
        "People": PEOPLE,
        "Products": [["Sku", "Product", "Price"], ["K5", "Kelpie K5", 1200], ["D1", "Dingo D1", 450]],
        "Regions": [["Region", "Manager"], ["EU", "Ines"], ["US", "Owen"]],
    })


def xlsx_wide(columns: int = 200, rows: int = 20) -> bytes:
    header = [f"Metric {c:03d}" for c in range(1, columns + 1)]
    data = [[r * 1000 + c for c in range(1, columns + 1)] for r in range(1, rows + 1)]
    return make_xlsx({"Wide": [header, *data]})


def xlsx_tall(rows: int = 50_000) -> bytes:
    import xlsxwriter

    buf = io.BytesIO()
    workbook = xlsxwriter.Workbook(buf, {"constant_memory": True, "in_memory": True})
    sheet = workbook.add_worksheet("Ledger")
    for c, h in enumerate(["Entry", "Account", "Debit", "Credit", "Memo"]):
        sheet.write(0, c, h)
    for r in range(1, rows + 1):
        sheet.write_row(r, 0, [r, f"ACC-{r % 97:03d}", r * 3, r * 2, f"memo line {r}"])
    workbook.close()
    return buf.getvalue()


def xlsx_merged() -> bytes:
    def build(wb: object) -> None:
        ws = wb.active  # type: ignore[attr-defined]
        ws.title = "Merged"
        ws.append(["Team", "Member", "Hours"])
        ws.append(["Platform", "Asha", 12])
        ws.append([None, "Ben", 9])
        ws.append(["Mobile", "Chen", 7])
        ws.merge_cells("A2:A3")  # one team label across two members
    return _wb_bytes(build)


def xlsx_formulas() -> bytes:
    """Formulas with the cached results a spreadsheet app saves, one of them an error."""
    import xlsxwriter

    buf = io.BytesIO()
    workbook = xlsxwriter.Workbook(buf, {"in_memory": True})
    ws = workbook.add_worksheet("Calc")
    ws.write_row(0, 0, ["Item", "Qty", "Unit", "Total", "Per unit"])
    ws.write_row(1, 0, ["Bolts", 10, 2])
    ws.write_formula(1, 3, "=B2*C2", None, 20)
    ws.write_formula(1, 4, "=D2/B2", None, 2)
    ws.write_row(2, 0, ["Nuts", 0, 3])
    ws.write_formula(2, 3, "=B3*C3", None, 0)
    ws.write_formula(2, 4, "=D3/B3", None, "#DIV/0!")
    workbook.close()
    return buf.getvalue()


def xlsx_formats() -> bytes:
    def build(wb: object) -> None:
        ws = wb.active  # type: ignore[attr-defined]
        ws.title = "Formats"
        ws.append(["Invoice", "Date", "Amount", "Discount"])
        ws.append(["INV-1", datetime(2024, 3, 15), 1234.5, 0.125])  # noqa: DTZ001 - a sheet date has no zone
        ws.append(["INV-2", date(2024, 12, 1), 99, 0.5])
        for row in ws.iter_rows(min_row=2):
            row[1].number_format = "yyyy-mm-dd"
            row[2].number_format = '"$"#,##0.00'
            row[3].number_format = "0.0%"
    return _wb_bytes(build)


def xlsx_hidden_and_empty_sheets() -> bytes:
    def build(wb: object) -> None:
        ws = wb.active  # type: ignore[attr-defined]
        ws.title = "Visible"
        for row in PEOPLE:
            ws.append(row)
        hidden = wb.create_sheet("Hidden")  # type: ignore[attr-defined]
        hidden.append(["Secret", "Value"])
        hidden.append(["Code", "H-42"])
        hidden.sheet_state = "hidden"
        wb.create_sheet("Empty")  # type: ignore[attr-defined]
    return _wb_bytes(build)


def xlsx_title_rows() -> bytes:
    return make_xlsx({"Report": [
        ["Quarterly Sales Report 2024"],
        ["Prepared by Finance"],
        [],
        ["Region", "Quarter", "Revenue"],
        ["EU", "Q1", 1000],
        ["US", "Q1", 2000],
        ["APAC", "Q2", 1500],
    ]})


def xlsx_two_row_header() -> bytes:
    def build(wb: object) -> None:
        ws = wb.active  # type: ignore[attr-defined]
        ws.title = "Budget"
        ws.append(["Department", "2023", None, "2024", None])
        ws.append([None, "Budget", "Actual", "Budget", "Actual"])
        ws.append(["Sales", 100, 90, 120, 130])
        ws.append(["Support", 50, 55, 60, 58])
        ws.merge_cells("B1:C1")
        ws.merge_cells("D1:E1")
        ws.merge_cells("A1:A2")
    return _wb_bytes(build)


def xlsx_key_value() -> bytes:
    return make_xlsx({"Profile": [
        ["Company", "Acme Pumps Ltd"],
        ["Founded", 1999],
        ["Headquarters", "Pune"],
        ["Employees", 420],
        ["CEO", "Asha Rao"],
    ]})


def xlsx_duplicate_headers() -> bytes:
    return make_xlsx({"Contacts": [
        ["Name", "Phone", "Name", "Phone"],
        ["Asha", "111", "Ben", "222"],
        ["Chen", "333", "Dee", "444"],
    ]})


def xlsx_leading_blank_rows() -> bytes:
    def build(wb: object) -> None:
        ws = wb.active  # type: ignore[attr-defined]
        ws.title = "Offset"
        for r, row in enumerate(PEOPLE, start=4):
            for c, value in enumerate(row, start=1):
                ws.cell(row=r, column=c, value=value)
    return _wb_bytes(build)


def xlsx_image_only() -> bytes:
    from openpyxl.drawing.image import Image as XlImage

    def build(wb: object) -> None:
        ws = wb.active  # type: ignore[attr-defined]
        ws.title = "Picture"
        ws.add_image(XlImage(io.BytesIO(make_png(40, 30))), "B2")
    return _wb_bytes(build)


def xlsx_chart_only() -> bytes:
    import xlsxwriter

    buf = io.BytesIO()
    workbook = xlsxwriter.Workbook(buf, {"in_memory": True})
    data = workbook.add_worksheet("Data")
    data.write_column(0, 0, [1, 2, 3])
    data.hide()
    chart_sheet = workbook.add_chartsheet("Chart")
    chart = workbook.add_chart({"type": "line"})
    chart.add_series({"values": "=Data!$A$1:$A$3"})
    chart_sheet.set_chart(chart)
    chart_sheet.activate()
    workbook.close()
    return buf.getvalue()


def _csv(rows: list[list[object]], delimiter: str = ",") -> str:
    import csv

    out = io.StringIO()
    csv.writer(out, delimiter=delimiter, lineterminator="\n").writerows(rows)
    return out.getvalue()


WORLD = [["Name", "City", "Note"], ["José Müller", "São Paulo", "café €5"], ["Zoë Ñúñez", "Málaga", "naïve résumé"]]
HINDI = [["नाम", "शहर", "राशि"], ["आशा राव", "पुणे", "१२००"], ["बेन ओडे", "दिल्ली", "८५०"]]


def csv_quoted_newlines() -> bytes:
    return _csv([["Id", "Comment"], [1, "first line\nsecond line"], [2, 'says "hi", then leaves']]).encode()


def csv_ragged() -> bytes:
    return b"Name,City,Amount\nAsha,Pune,1200,extra\nBen,Lagos\nChen,Xian,430\n"


def ods_minimal() -> bytes:
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" office:version="1.2">'
        "<office:body><office:spreadsheet><table:table table:name=\"Sheet1\">"
        + "".join(
            "<table:table-row>"
            + "".join(f'<table:table-cell office:value-type="string"><text:p>{v}</text:p></table:table-cell>' for v in row)
            + "</table:table-row>"
            for row in PEOPLE
        )
        + "</table:table></office:spreadsheet></office:body></office:document-content>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/vnd.oasis.opendocument.spreadsheet")
        z.writestr("content.xml", content)
        z.writestr(
            "META-INF/manifest.xml",
            '<?xml version="1.0" encoding="UTF-8"?><manifest:manifest '
            'xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0">'
            '<manifest:file-entry manifest:full-path="/" '
            'manifest:media-type="application/vnd.oasis.opendocument.spreadsheet"/>'
            '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
            "</manifest:manifest>",
        )
    return buf.getvalue()


def docx_tables_images_tracked() -> bytes:
    import docx

    document = docx.Document()
    document.add_heading("Pump maintenance", 1)
    document.add_paragraph("Station 14 was serviced in March.")
    grid = document.add_table(rows=3, cols=2)
    for r, row in enumerate([["Part", "Cost"], ["Impeller", "420"], ["Seal kit", "65"]]):
        for c, value in enumerate(row):
            grid.cell(r, c).text = value
    document.add_picture(io.BytesIO(make_png(60, 40)))
    para = document.add_paragraph("Approved by ")
    # A tracked insertion and deletion, as Word writes them.
    from docx.oxml import parse_xml

    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    para._p.append(parse_xml(f'<w:ins {ns} w:id="1" w:author="A" w:date="2024-01-01T00:00:00Z"><w:r><w:t>Ines Ortega</w:t></w:r></w:ins>'))
    para._p.append(parse_xml(f'<w:del {ns} w:id="2" w:author="A" w:date="2024-01-01T00:00:00Z"><w:r><w:delText>Owen Park</w:delText></w:r></w:del>'))
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def image_png_text() -> bytes:
    """A picture of printed text."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (900, 200), "white")
    ImageDraw.Draw(image).text((20, 60), "INVOICE 4471 TOTAL 1200 EUR", fill="black", font_size=48)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def image_jpg() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.open(io.BytesIO(image_png_text())).convert("RGB").save(buf, format="JPEG")
    return buf.getvalue()


def image_tiff_multipage() -> bytes:
    from PIL import Image

    page = Image.open(io.BytesIO(image_png_text())).convert("RGB")
    buf = io.BytesIO()
    page.save(buf, format="TIFF", save_all=True, append_images=[page.copy()])
    return buf.getvalue()


def pdf_text(pages: int = 2) -> bytes:
    lines = [f"Line {n}: pump station maintenance log, impeller and seal kit checked, cost 420 EUR." for n in range(36)]
    return make_pdf([[f"Page {p} pump station {p} serviced", *lines] for p in range(1, pages + 1)])


def pdf_scanned() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.open(io.BytesIO(image_png_text())).convert("RGB").save(buf, format="PDF")
    return buf.getvalue()


def pdf_mixed() -> bytes:
    """A text page followed by a scanned page."""
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(72, 750, "Text page: pump station 14 serviced")
    pdf.showPage()
    pdf.drawImage(ImageReader(io.BytesIO(image_png_text())), 40, 500, width=500, height=110)
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


def pdf_encrypted() -> bytes:
    from reportlab.lib import pdfencrypt

    return make_pdf([["Secret figures"]], encrypt=pdfencrypt.StandardEncryption("s3cret", ownerPassword="own"))  # type: ignore[arg-type]


SAMPLES: dict[str, Callable[[], tuple[str, str | None, bytes]]] = {
    # spreadsheets
    "xlsx-multi-sheet": lambda: ("xlsx", XLSX_MIME, xlsx_multi_sheet()),
    "xlsx-wide-200": lambda: ("xlsx", XLSX_MIME, xlsx_wide()),
    "xlsx-merged": lambda: ("xlsx", XLSX_MIME, xlsx_merged()),
    "xlsx-formulas": lambda: ("xlsx", XLSX_MIME, xlsx_formulas()),
    "xlsx-formats": lambda: ("xlsx", XLSX_MIME, xlsx_formats()),
    "xlsx-hidden-empty-sheets": lambda: ("xlsx", XLSX_MIME, xlsx_hidden_and_empty_sheets()),
    "xlsx-title-rows": lambda: ("xlsx", XLSX_MIME, xlsx_title_rows()),
    "xlsx-two-row-header": lambda: ("xlsx", XLSX_MIME, xlsx_two_row_header()),
    "xlsx-key-value": lambda: ("xlsx", XLSX_MIME, xlsx_key_value()),
    "xlsx-duplicate-headers": lambda: ("xlsx", XLSX_MIME, xlsx_duplicate_headers()),
    "xlsx-leading-blank-rows": lambda: ("xlsx", XLSX_MIME, xlsx_leading_blank_rows()),
    "xlsx-image-only": lambda: ("xlsx", XLSX_MIME, xlsx_image_only()),
    "xlsx-chart-only": lambda: ("xlsx", XLSX_MIME, xlsx_chart_only()),
    "xlsx-password": lambda: ("xlsx", XLSX_MIME, encrypted_xlsx()),
    "xlsx-truncated": lambda: ("xlsx", XLSX_MIME, xlsx_multi_sheet()[:700]),
    "csv-utf8": lambda: ("csv", CSV_MIME, _csv(WORLD).encode()),
    "csv-utf8-bom": lambda: ("csv", CSV_MIME, b"\xef\xbb\xbf" + _csv(WORLD).encode()),
    "csv-utf16": lambda: ("csv", CSV_MIME, _csv(WORLD).encode("utf-16")),
    "csv-cp1252": lambda: ("csv", CSV_MIME, _csv(WORLD).encode("cp1252")),
    "csv-latin1": lambda: ("csv", CSV_MIME, _csv([[c.replace("€", "EUR") for c in r] for r in WORLD]).encode("latin-1")),
    "csv-semicolon": lambda: ("csv", CSV_MIME, _csv(PEOPLE, ";").encode()),
    "tsv-tab": lambda: ("tsv", "text/tab-separated-values", _csv(PEOPLE, "\t").encode()),
    "csv-quoted-newlines": lambda: ("csv", CSV_MIME, csv_quoted_newlines()),
    "csv-ragged": lambda: ("csv", CSV_MIME, csv_ragged()),
    "csv-header-only": lambda: ("csv", CSV_MIME, b"Name,City,Amount\n"),
    "csv-empty": lambda: ("csv", CSV_MIME, b""),
    "csv-hindi": lambda: ("csv", CSV_MIME, _csv(HINDI).encode()),
    "ods": lambda: ("ods", "application/vnd.oasis.opendocument.spreadsheet", ods_minimal()),
    # documents
    "docx-tables-images-tracked": lambda: (
        "docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", docx_tables_images_tracked()
    ),
    "pptx": lambda: (
        "pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        make_pptx([("Roadmap", "Ship pump telemetry in Q3")], table=[["Quarter", "Goal"], ["Q3", "Telemetry"]]),
    ),
    "txt": lambda: ("txt", "text/plain", b"Pump station 14 was serviced in March.\nCost 420 EUR.\n"),
    "md": lambda: ("md", "text/markdown", b"# Pumps\n\nStation 14 serviced.\n\n| Part | Cost |\n|---|---|\n| Seal | 65 |\n"),
    "html": lambda: ("html", "text/html", b"<html><body><h1>Pumps</h1><p>Station 14 serviced.</p></body></html>"),
    "json": lambda: ("json", "application/json", b'{"station": 14, "parts": [{"name": "Seal", "cost": 65}]}'),
    "png": lambda: ("png", "image/png", image_png_text()),
    "jpg": lambda: ("jpg", "image/jpeg", image_jpg()),
    "tiff-multipage": lambda: ("tiff", "image/tiff", image_tiff_multipage()),
    "pdf-text": lambda: ("pdf", "application/pdf", pdf_text()),
    "pdf-scanned": lambda: ("pdf", "application/pdf", pdf_scanned()),
    "pdf-mixed": lambda: ("pdf", "application/pdf", pdf_mixed()),
    "pdf-encrypted": lambda: ("pdf", "application/pdf", pdf_encrypted()),
    "pdf-corrupt": lambda: ("pdf", "application/pdf", pdf_text()[:300]),
    "pdf-sparse-text": lambda: ("pdf", "application/pdf", make_pdf([["Memo: pump 14 serviced."]])),
    # odd files
    "zero-byte-xlsx": lambda: ("xlsx", XLSX_MIME, b""),
    "zero-byte-pdf": lambda: ("pdf", "application/pdf", b""),
    "pdf-named-xlsx": lambda: ("xlsx", XLSX_MIME, pdf_text()),
    "xlsx-named-csv": lambda: ("csv", CSV_MIME, xlsx_multi_sheet()),
    "docx-named-pdf": lambda: ("pdf", "application/pdf", make_docx("Title", ["Body"])),
}

LARGE: dict[str, Callable[[], tuple[str, str | None, bytes]]] = {
    "xlsx-50k-rows": lambda: ("xlsx", XLSX_MIME, xlsx_tall()),
    "pdf-40-pages": lambda: ("pdf", "application/pdf", pdf_text(40)),
    "csv-200mb": lambda: ("csv", CSV_MIME, big_csv(200 * 2**20)),
}


def big_csv(target_bytes: int) -> bytes:
    """A CSV of about ``target_bytes``, rows of ordinary width."""
    line = "{0},ACC-{1:03d},{2},{3},memo line {0} for the ledger export\n"
    out, size, r = [b"Entry,Account,Debit,Credit,Memo\n"], 0, 0
    while size < target_bytes:
        r += 1
        chunk = "".join(line.format(i, i % 97, i * 3, i * 2) for i in range(r, r + 10_000)).encode()
        r += 9_999
        out.append(chunk)
        size += len(chunk)
    return b"".join(out)
