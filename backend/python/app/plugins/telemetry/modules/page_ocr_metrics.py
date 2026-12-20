"""Metrics for reading the pages of a PDF that have no text layer, and for the notes a parse writes on its record."""

from app.plugins.telemetry.backend import METRICS_BACKEND

# cause: over_cap, unreadable, refused, no_model, error or uninspectable. Each page is counted once per parse.
PAGES_UNREAD = METRICS_BACKEND.counter(
    "page_ocr_pages_unread_total",
    "Pages without a text layer that were left as parsed instead of being read by OCR, by cause",
    ["cause"],
)

# where: in_process or service.
PARSE_NOTE_WRITE_FAILED = METRICS_BACKEND.counter(
    "parse_note_write_failed_total",
    "Notes on how a record was read that could not be written, so the record shows none",
    ["where"],
)
