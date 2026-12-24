import asyncio
import functools
import itertools
import json
import logging
import re
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from lxml import etree
from openpyxl.cell.cell import Cell, MergedCell
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from app.config.configuration_service import ConfigurationService
from app.core.org_context import spawn_in_request
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.exceptions.non_retryable import NonRetryableError
from app.models.blocks import (
    Block,
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    BlockType,
    DataFormat,
    GroupType,
    TableMetadata,
)
from app.modules.parsers import parse_pool
from app.modules.parsers.excel.limits import (
    CELL_DICT_BYTES,
    OUTPUT_BUDGET_FACTOR,
    excel_load_max_seconds,
    excel_max_text_bytes,
)
from app.modules.parsers.excel.prompt_template import (
    ExcelHeaderDetection,
    TableHeaders,
    excel_header_detection_prompt,
    excel_header_generation_prompt,
    sheet_summary_prompt,
    table_summary_prompt,
)
from app.modules.parsers.excel.workbook_model import (
    LoaderFailure,
    ModelMergedCell,
    SheetModel,
    WorkbookRefused,
    _utf8_len,
    get_cell_background_color,
    get_cell_font_color,
    load_workbook_model,
)
from app.modules.parsers.plain_table_layout import (
    KEY_VALUE_COLUMNS,
    ROW_CAP_KEY,
    SCAN_ROWS,
    first_row_layout,
    is_blank,
    plain_layout,
    row_cap_lead,
    table_row_cap,
    table_summary_lead,
)
from app.modules.pipeline.ai_mode import indexing_mode
from app.services.llm_gateway.gateway import get_llm_gateway, provider_key
from app.services.paid_cache.access import cached_model_call
from app.services.paid_cache.keys import (
    KIND_EXCEL_HEADERS,
    KIND_TABLE_SUMMARY,
)
from app.services.parsing.interface import ParseError, ParseErrorCode, ParseResult
from app.services.resource_governor.kinds import ParseKind
from app.utils.aimodels import INDEXING_SDK_RETRIES, coerce_message_content_to_text
from app.utils.concurrency import max_table_rows_for_llm, table_row_batch_size
from app.utils.cooperative_yield import ROW_SLICE_CELLS as _ROW_SLICE_CELLS
from app.utils.cooperative_yield import CooperativeYield
from app.utils.env_config import env_int, env_positive_int
from app.utils.error_class import (
    classify_error,
    error_text,
    log_failure,
    model_key_level,
)
from app.utils.indexing_helpers import deduplicate_headers, generate_simple_row_text
from app.utils.indexing_metrics import note_rows_over_budget
from app.utils.is_truncated import is_truncated
from app.utils.llm import get_llm_for_role
from app.utils.opik import get_llm_invoke_config
from app.utils.spool import SpoolHandle
from app.utils.streaming import (
    invoke_with_structured_output_and_reflection,
)
from app.utils.table_enrichment import (
    PlainRowText,
    RetryBudget,
    describe_row_dicts,
    fallback_table_summary,
    stored_row_texts,
    tables_without_model,
    with_plain_table_summaries,
)
from app.utils.table_row_memory import with_row_digest
from app.utils.user_errors import EXCEL_TOO_LARGE, UNREADABLE_FILE

__all__ = ["ExcelParser", "get_cell_background_color", "get_cell_font_color"]


# Module-level constants for Excel processing (mirror CSV parser)
NUM_SAMPLE_ROWS = 5  # Number of representative sample rows to select for header generation
MAX_HEADER_GENERATION_ROWS = 10  # Maximum number of rows to use for header generation
MAX_HEADER_DETECTION_ROWS = 4  # Check first 4 rows for multi-row headers
MIN_ROWS_FOR_HEADER_ANALYSIS = 1  # Minimum number of rows required for header analysis
MAX_HEADER_COUNT_RETRIES = 2  # Maximum retries when LLM returns wrong header count
EXCEL_HEADER_GENERATION_SAMPLE_SCAN_LIMIT = max(50, env_int("EXCEL_HEADER_GENERATION_SAMPLE_SCAN_LIMIT", 500))
EXCEL_MAX_TABLE_ROWS_TO_INDEX = env_positive_int("EXCEL_MAX_TABLE_ROWS_TO_INDEX", 20000)

# The load runs in a worker process that may grow by this much (see
# workbook_model.load_workbook_model); a workbook that needs more is refused.
# 1536 MB holds the heaviest workbooks measured to load within the ~2.3 GB
# per-process target (3.5 M cells at ~430 B, or 2 M formula cells at ~370 B),
# and the parent only receives the compact model.
EXCEL_LOAD_MAX_MB = env_positive_int("EXCEL_LOAD_MAX_MB", 1536)
EXCEL_LOAD_MAX_BYTES = EXCEL_LOAD_MAX_MB * 1024 * 1024
# Seconds the load may run (see limits.DEFAULT_LOAD_MAX_SECONDS): the pool's job timeout, and the
# worker's own CPU limit just above it. Past it the workbook is refused as too large.
EXCEL_LOAD_MAX_SECONDS = excel_load_max_seconds()
# Backstop on the XML decompressed, all parts together (checked in the worker).
EXCEL_MAX_SHEET_XML_BYTES = env_positive_int("EXCEL_MAX_SHEET_XML_MB", 400) * 1024 * 1024
# What the parent builds from the model is bounded twice, from one number (the name says characters
# for historical reasons; it is UTF-8 bytes of text). The worker refuses, before anything is built, a
# workbook whose cells would put more than this into blocks (a shared string counted per use, the
# header row once per row): an estimate from the input. The real bound is the running
# ``_OutputBudget`` of three times this (1.4 GB by default) in parent memory, charged by every
# block-building path for the text it produces (x2: string, block copy and serialised form) and for
# every cell dict, row dict, block and group at its measured size, and released when a sheet's cell
# dicts are freed. It raises EXCEL_TOO_LARGE as soon as it is spent. 1.4 GB plus the ~0.8 GB import
# floor and the model keeps the parent near 2.3 GB.
EXCEL_MAX_TEXT_CHARS = excel_max_text_bytes()


# Parent memory per structure built, measured (tracemalloc and RSS deltas, openpyxl 3.1.5 values from
# the compact model): one cell dict from `_process_cell` / `_process_sheet` with its style dicts,
# one TABLE_ROW block with its data dict, a block group, and a `{header: value}` row dict.
_CELL_DICT_BYTES = CELL_DICT_BYTES  # defined with the merged-range cap that derives from it
_BLOCK_BYTES = 2100
_GROUP_BYTES = 4000
# A row dict (64) plus the processed-row dict that holds it (3 keys, 184) and its slot in the rows list.
_ROW_DICT_BASE_BYTES = 256
_ROW_DICT_CELL_BYTES = 48
# Fixed per-object overhead, measured with tracemalloc over 20 000 objects (CPython 3.12): a table's
# dict of 8 keys with its headers list, data list and range tuple (about 520 B with no rows), a row
# list (56 B + 8 B a cell, rounded up by append), a processed table (dict of 4 keys, location dict,
# rows list: about 550-780 B). Rounded up with margin. Without them a sheet of many small tables
# held 1.12x (tracemalloc) to 1.31x (RSS) what it was charged.
_TABLE_BYTES = 2048
_TABLE_ROW_LIST_BYTES = 96
_TABLE_LIST_SLOT_BYTES = 8
_PROCESSED_TABLE_BYTES = 2048
# Memory held per byte of text: the string, its copy in the block, and the serialised form.
_TEXT_WEIGHT = 2
# A cell value put into an LLM prompt is cut to this many characters. Prompt builders copy their
# input several times (repr, f-string, json, message formatting), so an uncut value of hundreds of MB
# would cost several times the output budget before anything is charged. The header and summary
# prompts only need the shape of a value; the row-text prompt keeps long prose in full.
_PROMPT_SAMPLE_CHARS = 2000
_PROMPT_ROW_VALUE_CHARS = 20000
# Copies of a row-text prompt's text alive at once: cut values, json, numbered rows, joined text, messages.
_PROMPT_COPIES = 5


def _cut_for_prompt(value: object, limit: int) -> object:
    """``value`` with a string cut to ``limit`` characters (a slice copies only the kept part)."""
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "...[cut]"
    return value


class _OutputBudget:
    """Running estimate of the parent memory the parser has built, in bytes.

    Charged as each thing is created: text (UTF-8 bytes x ``_TEXT_WEIGHT``), cell dicts, row dicts,
    blocks and groups at their measured sizes. What is freed again (the cell dicts of a sheet once
    its blocks exist) is released, so the figure follows what is live. When it is spent the load is
    refused as EXCEL_TOO_LARGE. The limit is three times ``EXCEL_MAX_TEXT_CHARS``: 1.4 GB by default,
    which with the import floor and the model keeps the parent near 2.3 GB.
    """

    __slots__ = ("left",)

    def __init__(self, limit: int) -> None:
        self.left = limit

    def charge(self, nbytes: int) -> None:
        self.left -= nbytes
        if self.left < 0:
            raise _too_large("the parser would hold more than the output budget")

    def release(self, nbytes: int) -> None:
        self.left += nbytes

    def charge_text(self, *texts: object) -> None:
        self.charge(_TEXT_WEIGHT * sum(_utf8_len(t) for t in texts if isinstance(t, str)))

    def charge_cells(self, count: int) -> None:
        self.charge(count * _CELL_DICT_BYTES)

    def release_cells(self, count: int) -> None:
        self.release(count * _CELL_DICT_BYTES)

    def table_row_bytes(self, columns: int) -> int:
        """What the list that holds one table row's cells costs (its cells are charged apart)."""
        return _TABLE_ROW_LIST_BYTES + _TABLE_LIST_SLOT_BYTES * columns


def _too_large(detail: str = "") -> ParseError:
    return ParseError(
        ParseErrorCode.INVALID_INPUT,
        EXCEL_TOO_LARGE,
        details={"max_load_mb": EXCEL_LOAD_MAX_MB, "reason": detail},
    )


def _loader_error(failure: LoaderFailure) -> Exception:
    """The error the loader raised in the worker, rebuilt where it cannot be pickled."""
    if (failure.module, failure.name) == ("lxml.etree", "XMLSyntaxError"):
        return etree.XMLSyntaxError(failure.message, 0, 0, 0)
    return ParseError(ParseErrorCode.PARSE_FAILED, UNREADABLE_FILE)


def _refusal(refused: WorkbookRefused) -> ParseError:
    if refused.reason == "too_large":
        return _too_large(refused.detail)
    return ParseError(ParseErrorCode.PARSE_FAILED, UNREADABLE_FILE)


MAX_NUMBER_FORMAT_CHARS = 255

# Built-in Excel date format codes mapping
BUILTIN_DATE_FORMATS = {
    14: "mm/dd/yyyy",
    15: "d-mmm-yy",
    16: "d-mmm",
    17: "mmm-yy",
    18: "h:mm AM/PM",
    19: "h:mm:ss AM/PM",
    20: "h:mm",
    21: "h:mm:ss",
    22: "m/d/yy h:mm",
}

# Common Excel datetime format whitelist - maps Excel format to (Python strftime format, needs_leading_zero_strip)
# Covers 80-90% of real-world usage with simple, maintainable mappings
# Format: "excel_format": ("python_format", "strip_pattern")
# strip_pattern: "d"=day, "m"=month, "h"=hour, "dm"=day+month, etc.
COMMON_FORMAT_WHITELIST = {
    # Date-only formats (no ambiguity - mm is always month)
    "mm/dd/yyyy": ("%m/%d/%Y", ""),
    "dd/mm/yyyy": ("%d/%m/%Y", ""),
    "yyyy-mm-dd": ("%Y-%m-%d", ""),
    "mm-dd": ("%m-%d", ""),
    "mm/yy": ("%m/%y", ""),
    "mm-yyyy": ("%m-%Y", ""),
    "dd-mmm-yy": ("%d-%b-%y", ""),
    "d-mmm-yy": ("%d-%b-%y", "d"),
    "mmm-yyyy": ("%b-%Y", ""),
    "mmm-yy": ("%b-%y", ""),
    "d-mmm": ("%d-%b", "d"),
    "mmmm yyyy": ("%B %Y", ""),
    "mmmm d, yyyy": ("%B %d, %Y", "d"),

    # Time-only formats (no ambiguity - mm is always minute with colons)
    "h:mm": ("%H:%M", "h"),
    "hh:mm": ("%H:%M", ""),
    "hh:mm:ss": ("%H:%M:%S", ""),
    "h:mm:ss": ("%H:%M:%S", "h"),
    # Keys are lowercase; format_excel_datetime lowercases Excel formats before lookup.
    "h:mm am/pm": ("%I:%M %p", "h"),
    "hh:mm am/pm": ("%I:%M %p", ""),
    "h:mm:ss am/pm": ("%I:%M:%S %p", "h"),
    "hh:mm:ss am/pm": ("%I:%M:%S %p", ""),

    # Combined date-time formats (first mm=month, second mm=minute)
    "mm/dd/yyyy h:mm": ("%m/%d/%Y %H:%M", "h"),
    "mm/dd/yyyy hh:mm": ("%m/%d/%Y %H:%M", ""),
    "dd/mm/yyyy h:mm": ("%d/%m/%Y %H:%M", "h"),
    "dd/mm/yyyy hh:mm": ("%d/%m/%Y %H:%M", ""),
    "dd-mm-yyyy hh:mm": ("%d-%m-%Y %H:%M", ""),
    "mm/dd/yyyy hh:mm:ss": ("%m/%d/%Y %H:%M:%S", ""),
    "mm/dd/yy, h:mm:ss": ("%m/%d/%y, %H:%M:%S", "h"),
    "m/d/yy h:mm": ("%m/%d/%y %H:%M", "dmh"),
    "m/d/yyyy h:m": ("%m/%d/%Y %H:%M", "dmh"),
    "dd-mmm-yy hh:mm": ("%d-%b-%y %H:%M", ""),
    "mmm dd, yyyy h:mm am/pm": ("%b %d, %Y %I:%M %p", "dh"),
    "mm/dd/yyyy h:mm am/pm": ("%m/%d/%Y %I:%M %p", "h"),

    # Edge cases that are uncommon but appear in tests
    "mm:ss": ("%M:%S", ""),  # Minutes:seconds format (no hours)
    "hh : mm : ss": ("%H : %M : %S", ""),  # Spaces around colons
}


def _resolve_builtin_format(number_format: str) -> str:
    """
    Convert built-in Excel format codes (14-22) to format strings.

    Args:
        number_format: Excel format code or string

    Returns:
        Format string (either from BUILTIN_DATE_FORMATS or original)
    """
    if number_format.isdigit():
        code = int(number_format)
        return BUILTIN_DATE_FORMATS.get(code, number_format)
    return number_format


def _strip_leading_zeros(formatted: str, strip_pattern: str) -> str:
    """
    Strip leading zeros from formatted datetime string based on pattern.

    Args:
        formatted: The formatted datetime string
        strip_pattern: String indicating what to strip ("d"=day, "m"=month, "h"=hour, or combinations)

    Returns:
        String with leading zeros stripped as specified
    """
    if not strip_pattern:
        return formatted

    # Strip leading zeros from day (e.g., "05" -> "5")
    if 'd' in strip_pattern:
        formatted = re.sub(r'(?<![0-9])0([1-9])(?=[^0-9]|$)', r'\1', formatted)

    # Strip leading zeros from month (e.g., "03" -> "3")
    if 'm' in strip_pattern:
        # Strip all matching occurrences (consistent with day/hour handling)
        # Note: In practice, when 'm' is in strip_pattern, 'd' is usually also present,
        # and the day pattern above will have already stripped matching patterns
        formatted = re.sub(r'(?<![0-9])0([1-9])', r'\1', formatted)

    # Strip leading zeros from hours (e.g., "02:30" -> "2:30")
    if 'h' in strip_pattern:
        formatted = re.sub(r'(?<![0-9])0([1-9])(?=:)', r'\1', formatted)

    return formatted


def _apply_post_processing(formatted: str, original_format: str, strip_pattern: str = "") -> str:
    """
    Apply Excel-specific formatting nuances.

    Args:
        formatted: The formatted datetime string
        original_format: The original Excel format string
        strip_pattern: Pattern for stripping leading zeros

    Returns:
        Post-processed formatted string
    """
    # Strip leading zeros if needed
    formatted = _strip_leading_zeros(formatted, strip_pattern)

    # Lowercase month abbreviations if original format had lowercase 'mmm'
    if 'mmm' in original_format.lower() and 'mmmm' not in original_format.lower():
        for month in ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
                      'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']:
            if month in formatted:
                formatted = formatted.replace(month, month.lower(), 1)
                break

    return formatted


def _resolve_ambiguous_format(format_str: str) -> str:
    """
    Handle formats not in whitelist using simple regex heuristics.

    Key insight:
    - 'mm' or 'm' adjacent to ':' (with colon) → minute
    - 'mm' or 'm' in date context (no colons nearby) → month
    - For combined formats, mark time-context 'mm'/'m' before replacing

    Args:
        format_str: Excel format string

    Returns:
        Python strftime format string
    """
    python_format = format_str

    # 1. Handle month/day names first (no ambiguity)
    python_format = python_format.replace("mmmm", "%B")
    python_format = python_format.replace("dddd", "%A")
    python_format = python_format.replace("mmm", "%b")
    python_format = python_format.replace("ddd", "%a")

    # 2. Handle years
    python_format = python_format.replace("yyyy", "%Y")
    python_format = python_format.replace("yy", "%y")

    # 3. Detect if format has time component
    has_time = bool(re.search(r'(?<![a-z])h+(?![a-z])', format_str, re.IGNORECASE))
    has_am_pm = 'am/pm' in format_str.lower() or 'a/p' in format_str.lower()

    # 4. Handle AM/PM
    python_format = re.sub(r'AM/PM', '%p', python_format, flags=re.IGNORECASE)
    python_format = re.sub(r'A/P', '%p', python_format, flags=re.IGNORECASE)

    # 5. Handle hours (context-sensitive: 12-hour vs 24-hour based on AM/PM)
    if 'hh' in python_format.lower():
        if has_am_pm:
            python_format = re.sub(r'hh', '%I', python_format, flags=re.IGNORECASE)
        else:
            python_format = re.sub(r'hh', '%H', python_format, flags=re.IGNORECASE)

    if re.search(r'(?<!%)h(?![a-zA-Z])', python_format, flags=re.IGNORECASE):
        if has_am_pm:
            python_format = re.sub(r'(?<!%)h(?![a-zA-Z])', '%I', python_format, flags=re.IGNORECASE)
        else:
            python_format = re.sub(r'(?<!%)h(?![a-zA-Z])', '%H', python_format, flags=re.IGNORECASE)

    # 6. Handle seconds
    python_format = python_format.replace("ss", "%S")
    python_format = re.sub(r'(?<!%)s(?![a-zA-Z])', '%S', python_format)

    # 7. Handle ambiguous 'mm' using context - IMPORTANT: Mark time-context mm FIRST
    if has_time:
        # Special case: mm:ss format (no hours) - mm is minutes
        if not bool(re.search(r'[hH%]', python_format)):
            python_format = python_format.replace('mm', '%M')
        else:
            # Mark time-context mm with placeholders to preserve them
            # Match :mm or mm: (with optional spaces)
            python_format = re.sub(r':\s*mm(?![m:])', ':__MINUTE_MM__', python_format)
            python_format = re.sub(r'(?<![m:])mm\s*:', '__MINUTE_MM__:', python_format)

            # Now replace any remaining mm (date context) with month
            python_format = python_format.replace('mm', '%m')

            # Replace placeholders with minute format
            python_format = python_format.replace('__MINUTE_MM__', '%M')
    else:
        # Date-only: mm → month
        python_format = python_format.replace('mm', '%m')

    # 8. Handle 'dd' - day with leading zero
    python_format = python_format.replace("dd", "%d")

    # 9. Handle single 'd' - day (will strip leading zero in post-processing)
    if re.search(r'(?<!%)d(?![a-zA-Z])', python_format):
        python_format = re.sub(r'(?<!%)d(?![a-zA-Z])', '%d', python_format)

    # 10. Handle single 'm' - month or minute (context-dependent, will strip leading zero in post-processing)
    if re.search(r'(?<!%)m(?![a-zA-Z])', python_format):
        if has_time:
            # Mark time-context m with placeholders
            python_format = re.sub(r':\s*m(?![ma-zA-Z])', ':__MINUTE_M__', python_format)
            python_format = re.sub(r'(?<![m:])m\s*:', '__MINUTE_M__:', python_format)

            # Remaining 'm' is month
            python_format = re.sub(r'(?<!%)m(?![a-zA-Z_])', '%m', python_format)

            # Replace placeholders
            python_format = python_format.replace('__MINUTE_M__', '%M')
        else:
            # Date-only: m → month
            python_format = re.sub(r'(?<!%)m(?![a-zA-Z])', '%m', python_format)

    return python_format


def _lowercase_preserving_quoted_literals(format_str: str) -> str:
    """Lowercase format tokens while preserving the casing of quoted literals (e.g. "UTC")."""
    parts = re.split(r'("[^"]*")', format_str)
    return "".join(part if part.startswith('"') else part.lower() for part in parts)


def _duration(value: timedelta) -> str:
    """A length of time (a cell under ``[h]:mm``) as hours, minutes and, when there are any, seconds: ``30:15``."""
    seconds = round(abs(value.total_seconds()))
    shown = f"{seconds // 3600}:{seconds // 60 % 60:02}" + (f":{seconds % 60:02}" if seconds % 60 else "")
    return f"-{shown}" if value < timedelta() else shown


def format_excel_datetime(
    dt_value: datetime | time | timedelta | str | int | float | None, number_format: str,
) -> str | int | float | None:
    """
    Apply Excel number format to datetime value using whitelist-based approach.

    Supported formats:
    - Built-in Excel codes: 14-22 (mm/dd/yyyy, h:mm, etc.)
    - Common date formats: mm/dd/yyyy, dd/mm/yyyy, yyyy-mm-dd, m/d/yy, etc.
    - Common time formats: h:mm, hh:mm:ss, h:mm AM/PM, etc.
    - Mixed formats: mm/dd/yyyy h:mm, m/d/yy h:mm
    - Month names: mmm-yyyy, dd-mmm-yy, mmmm yyyy

    Unsupported/edge case formats fall back to ISO format.

    Args:
        dt_value: The cell value (may or may not be a datetime)
        number_format: The Excel number format code (e.g., "mmm-yyyy", "dd-mmm-yy")

    Returns:
        Formatted string if datetime with valid format, otherwise original value
    """
    # Early returns for non-datetime values. openpyxl represents time-only
    # cells (e.g. number_format "h:mm:ss") as datetime.time, not datetime.datetime,
    # and lengths of time ("[h]:mm") as timedelta.
    if isinstance(dt_value, timedelta):
        return _duration(dt_value)
    if not isinstance(dt_value, (datetime, time)):
        return dt_value

    if not number_format or number_format == "General":
        return dt_value.isoformat()

    # Excel never writes a format longer than 255 characters; openpyxl does not enforce it, and a
    # long quoted literal would be rendered into every date cell.
    number_format = number_format[:MAX_NUMBER_FORMAT_CHARS]

    try:
        # Step 1: Resolve built-in format codes (14-22) to format strings
        format_str = _resolve_builtin_format(number_format)
        # Excel date/time tokens are case-insensitive (DD-MMM-YYYY, HH:MM, etc.).
        # Normalize so whitelist lookup and _resolve_ambiguous_format see lowercase tokens,
        # but keep quoted literal text (e.g. "UTC") exactly as authored.
        format_str = _lowercase_preserving_quoted_literals(format_str)

        # Step 2: Try whitelist first (covers 80-90% of cases with simple lookup)
        if format_str in COMMON_FORMAT_WHITELIST:
            python_fmt, strip_pattern = COMMON_FORMAT_WHITELIST[format_str]
            formatted = dt_value.strftime(python_fmt)
            return _apply_post_processing(formatted, format_str, strip_pattern)

        # Step 3: Try simple regex resolution for non-whitelisted formats
        python_fmt = _resolve_ambiguous_format(format_str)
        formatted = dt_value.strftime(python_fmt)
        return _apply_post_processing(formatted, format_str, "")

    except Exception:
        # Fallback to ISO for truly unsupported formats
        return dt_value.isoformat()


def _label(value: object) -> str:
    return KEY_VALUE_COLUMNS[0] if value is None or not str(value).strip() else str(value)


_FORMAT_LITERALS = re.compile(r'"[^"]*"|\\.')


def _percent(value: object, number_format: str) -> object:
    """A fraction under a percent format as the sheet shows it (0.125 under "0.0%" is "12.5%", rounded half up as
    Excel does). A quoted or escaped "%" is a literal, not a percent format."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    section = _FORMAT_LITERALS.sub("", number_format.split(";")[0])
    if "%" not in section:
        return value
    decimals = section.split("%")[0].partition(".")[2].count("0")
    shown = (Decimal(repr(value)) * 100).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    return f"{shown}%"


def shown_value(cell: Cell | MergedCell | ModelMergedCell, *, percent: bool = True) -> object:
    """The value a person sees in ``cell``: a merged cell shows its range's top-left value, a date or time its format,
    and (``percent``) a fraction under a percent format the percentage."""
    if isinstance(cell, ModelMergedCell):
        cell = cell.anchor_cell()
    elif isinstance(cell, MergedCell):
        merged = next((r for r in cell.parent.merged_cells.ranges if cell.coordinate in r), None)
        if merged is None:
            return None
        cell = cell.parent.cell(row=merged.min_row, column=merged.min_col)
    value = cell.value
    if not hasattr(cell, "number_format"):
        return value
    if isinstance(value, (datetime, time, timedelta)):
        return format_excel_datetime(value, cell.number_format)
    return _percent(value, cell.number_format or "") if percent else value


class ExcelParser:
    def __init__(self, logger: logging.Logger,config_service: ConfigurationService) -> None:
        self.logger = logger
        self.config_service = config_service
        self.workbook = None
        self.file_binary = None
        self._output = _OutputBudget(OUTPUT_BUDGET_FACTOR * EXCEL_MAX_TEXT_CHARS)
        # Lets the event loop run during the loops below that have no await of their own.
        self._pacer = CooperativeYield()

        # Store prompts
        self.sheet_summary_prompt = sheet_summary_prompt
        self.table_summary_prompt = table_summary_prompt

        # Configure retry parameters
        self.max_retries = 3
        self.min_wait = 1  # seconds
        self.max_wait = 10  # seconds
    
    async def parse(
        self,
        content: bytes,
        record_name: str,
        config: dict[str, Any] | None = None,
    ) -> ParseResult:
            document_parser = self.new_document_parser()
            plain = await tables_without_model(config)
            llm = None
            if not plain:
                llm, _ = await get_llm_for_role(
                    self.config_service, "indexing", reasoning_effort="low", sdk_retries=INDEXING_SDK_RETRIES,
                )
            # openpyxl's load is synchronous and can take seconds on large
            # workbooks; keep it off the event loop.
            await asyncio.to_thread(document_parser.load_workbook_from_binary, content)
            # The org's mode, not the table-summary setting: a cloud org may turn table summaries off too.
            private = (await indexing_mode()).private
            if llm is None:
                blocks_containers = await document_parser.create_blocks_plain(private=private)
            else:
                # Only a Private mode asks for the row cap's note: the cloud call stays as it was.
                blocks_containers = await document_parser.create_blocks(llm, **({"private_mode": True} if private else {}))

            return ParseResult(
                block_container=blocks_containers,
                metadata={"record_name": record_name},
            )

    def new_document_parser(self) -> "ExcelParser":
        """A parser for one document.

        The loaded workbook is instance state, and callers hold one shared
        ExcelParser while block creation awaits LLM calls; parsing on the shared
        instance lets a concurrent document replace the workbook mid-parse.
        """
        return ExcelParser(self.logger, self.config_service)

    def load_workbook_from_binary(self, file_binary: bytes) -> None:
        """Load workbook from binary (no LLM calls).

        This is the first phase of Excel processing - pure parsing without LLM calls.
        Blocks the calling thread (every caller runs it off the event loop). The
        openpyxl load happens in a memory-limited worker process; ``self.workbook``
        becomes the compact model it sends back, never an openpyxl workbook.
        A workbook the worker cannot hold raises ``ParseError(EXCEL_TOO_LARGE)``.
        """
        self.logger.debug("Loading workbook from binary data")
        self.file_binary = file_binary
        self._load(file_binary, len(file_binary) if file_binary else 0)

    def load_workbook_from_spool(self, handle: SpoolHandle) -> None:
        """``load_workbook_from_binary`` for a record's spool file: the load job carries the path and the worker opens
        the file read-only, so neither this process nor the job holds the workbook's bytes. The caller keeps the
        handle until this returns. Blocks the calling thread."""
        self.logger.debug("Loading workbook from the spool file")
        self._load(handle.path if handle.size else b"", handle.size)

    def _load(self, source: bytes | str, size: int) -> None:
        self._output = _OutputBudget(OUTPUT_BUDGET_FACTOR * EXCEL_MAX_TEXT_CHARS)
        if not source:
            return
        try:
            model = parse_pool.run_blocking(
                load_workbook_model,
                source,
                EXCEL_LOAD_MAX_BYTES,
                EXCEL_MAX_SHEET_XML_BYTES,
                EXCEL_MAX_TEXT_CHARS,
                EXCEL_LOAD_MAX_SECONDS,
                label="xlsx workbook",
                size=size,
                timeout=EXCEL_LOAD_MAX_SECONDS,
                kind=ParseKind.EXCEL_LOAD,
            )
        except WorkbookRefused as refused:
            raise _refusal(refused) from None
        except parse_pool.ParseWorkerError as error:
            if error.cause == "timed_out":
                # the pool stopped the worker: a workbook that takes this long is refused, not retried
                raise _too_large(f"the load ran past {EXCEL_LOAD_MAX_SECONDS} s") from None
            if error.cause == "at_memory_limit":
                raise _too_large(f"the load stayed at its {EXCEL_LOAD_MAX_BYTES}-byte allowance") from None
            raise
        except LoaderFailure as failure:
            raise _loader_error(failure) from None
        except zipfile.BadZipFile:
            # A damaged file, or another format named .xlsx, which the worker hands back as is.
            # As a 500 the indexer retried it as an outage, and every copy of the same bytes
            # waited for the one before it to give up.
            raise ParseError(ParseErrorCode.PARSE_FAILED, UNREADABLE_FILE) from None
        self.workbook = model
        self.logger.info(
            "Workbook loaded with %d sheets: %s (worker peak %d MB)",
            len(model.sheetnames), model.sheetnames, model.worker_peak_kb // 1024,
        )

    async def create_blocks(self, llm: BaseChatModel, *, private_mode: bool = False) -> BlocksContainer:
        """Create blocks from loaded workbook (involves LLM calls).

        This is the second phase - involves LLM calls for table summaries and row descriptions.
        Must call load_workbook_from_binary() first. A table cut at ``EXCEL_MAX_TABLE_ROWS_TO_INDEX`` gets a ``row_cap``
        entry, from which the record's note is made. ``private_mode`` (a Private AI mode) also says so in the table's
        summary, as the plain path does, and shows a percentage as the sheet does.
        """
        self.logger.debug("Starting block creation from workbook with LLM")
        self._private_mode = private_mode
        try:
            result = await self.get_blocks_from_workbook(llm)
            self.logger.debug(f"Block creation completed. Generated {len(result.blocks)} blocks and {len(result.block_groups)} block groups")
            return result
        finally:
            if self.workbook:
                self.logger.debug("Closing workbook")
                self.workbook.close()

    async def parse_workbook(self, content: bytes) -> BlocksContainer:
        """Parse workbook from binary without LLM, for use by the Parsing Service.

        Produces a basic SHEET → TABLE → TABLE_ROW block hierarchy using
        ``generate_simple_row_text`` for row descriptions instead of LLM calls.
        """
        await asyncio.to_thread(self.load_workbook_from_binary, content)
        try:
            return self._build_basic_block_container()
        finally:
            if self.workbook:
                self.workbook.close()

    async def create_blocks_plain(self, *, private: bool = True) -> BlocksContainer:
        """Blocks with no model call, for an org whose AI mode turns table summaries off: each sheet one table,
        every row as plain text with its headers, and a table summary written without the model. In a Private mode
        (``private``) a sheet past ``table_row_cap()`` rows is indexed up to it and says so in its summary; a cloud
        org that turned table summaries off keeps every row."""
        return with_plain_table_summaries(
            await self.create_blocks_lightweight(max_table_rows=table_row_cap() if private else None, private=private)
        )

    async def create_blocks_lightweight(
        self, max_rows: int | None = None, *, max_table_rows: int | None = None, private: bool = False,
    ) -> BlocksContainer:
        """Create blocks from a loaded workbook without LLM enrichment.

        Must call ``load_workbook_from_binary()`` first. Used by chat attachment
        upload where latency matters and the chat LLM will see the raw blocks.
        ``private`` (a Private AI mode) reads each sheet by its layout and its cells as shown
        (``_process_sheet``); without it the output is the cloud's, unchanged.
        """
        self.logger.debug("Starting lightweight (no-LLM) block creation from workbook")
        try:
            return await asyncio.to_thread(self._build_basic_block_container, max_rows, max_table_rows, private)
        finally:
            if self.workbook:
                self.logger.debug("Closing workbook")
                self.workbook.close()

    def _build_basic_block_container(
        self, max_rows: int | None = None, max_table_rows: int | None = None, private: bool = False,  # noqa: FBT001, FBT002 - passed positionally to a thread or worker
    ) -> BlocksContainer:
        """Build a BlocksContainer from the loaded workbook without LLM calls.

        Mirrors the structure of ``get_blocks_from_workbook`` but treats each
        sheet as a single flat table and uses ``generate_simple_row_text`` for
        all row descriptions.
        """
        if not self.workbook:
            return BlocksContainer(blocks=[], block_groups=[])

        blocks: list[Block] = []
        block_groups: list[BlockGroup] = []
        rows_emitted = 0

        for sheet_idx, sheet_name in enumerate(self.workbook.sheetnames, 1):
            if max_rows is not None and rows_emitted >= max_rows:
                break

            remaining = None if max_rows is None else max_rows - rows_emitted
            sheet_data = self._process_sheet(
                self.workbook[sheet_name], max_data_rows=remaining, table_cap=max_table_rows, private=private,
            )
            headers: list = sheet_data.get("headers") or []
            rows: list = sheet_data.get("data") or []
            held_cells = len(headers) + sum(len(r) for r in rows)

            if not rows:
                del sheet_data, headers, rows
                self._output.release_cells(held_cells)
                continue

            # A repeated header is suffixed (Name, Name_2), as the CSV path does: keyed by it, a row kept one value.
            col_names = KEY_VALUE_COLUMNS if sheet_data["key_value"] else deduplicate_headers([
                str(h) if h is not None else f"col_{i}"
                for i, h in enumerate(headers)
            ])
            caption = sheet_data["caption"]
            indexed, total = sheet_data["rows_indexed"], sheet_data["rows_total"]
            lead = table_summary_lead(caption, indexed, total)
            # the sheet name is written into the sheet group, the table group and every block
            self._output.charge_text(sheet_name, sheet_name, *col_names)
            self._output.charge(2 * _GROUP_BYTES)

            # SHEET group
            sg_idx = len(block_groups)
            block_groups.append(
                BlockGroup(
                    index=sg_idx,
                    name=sheet_name,
                    type=GroupType.SHEET,
                    parent_index=None,
                    data={"sheet_name": sheet_name, "table_count": 1},
                    format=DataFormat.JSON,
                )
            )

            # TABLE group (one per sheet in the basic non-LLM path)
            tg_idx = len(block_groups)
            block_groups.append(
                BlockGroup(
                    index=tg_idx,
                    name=caption or None,
                    type=GroupType.TABLE,
                    parent_index=sg_idx,
                    table_metadata=TableMetadata(
                        num_of_rows=len(rows),
                        num_of_cols=len(headers),
                        num_of_cells=len(rows) * len(headers),
                    ),
                    data={
                        # the title rows and the row cap lead the summary; the plain summary is added after them
                        "table_summary": f"{lead} {fallback_table_summary(col_names, len(rows))}" if lead else "",
                        "column_headers": col_names,
                        "sheet_number": sheet_idx,
                        "sheet_name": sheet_name,
                    },
                    format=DataFormat.JSON,
                )
            )

            if total > indexed:
                block_groups[tg_idx].data[ROW_CAP_KEY] = {
                    "indexed": indexed, "total": total, "where": f"sheet {sheet_name}",
                }

            # TABLE_ROW blocks
            row_indices: list[int] = []
            for ri, row in enumerate(rows):
                row_data = (
                    {_label(row[0].get("value")): row[1].get("value") if len(row) > 1 else None}
                    if sheet_data["key_value"] else {
                        (col_names[ci] if ci < len(col_names) else f"col_{ci}"): cell.get("value")
                        for ci, cell in enumerate(row)
                    }
                )
                bi = len(blocks)
                row_text = generate_simple_row_text(row_data)
                self._output.charge_text(row_text, sheet_name)
                self._output.charge(_BLOCK_BYTES)
                row_num = row[0].get("row", ri + 2) if row else ri + 2
                blocks.append(
                    Block(
                        index=bi,
                        type=BlockType.TABLE_ROW,
                        format=DataFormat.JSON,
                        data={
                            "row_natural_language_text": row_text,
                            "row_number": int(row_num),
                            "row_end_number": int(row_num),
                            "row_count": 1,
                            "sheet_number": sheet_idx,
                            "sheet_name": sheet_name,
                        },
                        parent_index=tg_idx,
                    )
                )
                row_indices.append(bi)

            block_groups[tg_idx].children = BlockGroupChildren.from_indices(
                block_indices=row_indices
            )
            block_groups[sg_idx].children = BlockGroupChildren.from_indices(
                block_group_indices=[tg_idx]
            )
            rows_emitted += len(rows)
            # this sheet's cell dicts are freed before the next sheet's are built
            del sheet_data, headers, rows
            self._output.release_cells(held_cells)

        self.logger.info(
            "Basic (no-LLM) workbook parsing complete: %d blocks, %d block groups",
            len(blocks),
            len(block_groups),
        )
        return BlocksContainer(blocks=blocks, block_groups=block_groups)

    def _json_default(self, obj: object) -> str:
        if isinstance(obj, (datetime, time)):
            return obj.isoformat()
        return str(obj)

    def _process_sheet(
        self, sheet: Worksheet, max_data_rows: int | None = None, table_cap: int | None = None, *,
        private: bool = False,
    ) -> dict[str, Any]:
        """Process individual sheet and extract cell data.

        ``max_data_rows`` bounds how many data rows are read from ``iter_rows``,
        so callers with a row cap (e.g. chat attachment uploads) don't pay the
        cost of building every row of a large sheet just to truncate it after.
        ``table_cap`` keeps that many data rows with a value and counts the ones past it: ``rows_indexed`` of
        ``rows_total``, both counting rows with a value only. ``private`` (a Private AI mode) reads the header from
        the sheet's layout (``plain_layout``) and the cells as shown (``shown_value``); without it the first row with a
        value is the header, a merged cell past its range's first is empty and a cell's value is its raw one, as
        before (the cloud's chat attachments).
        """
        try:
            self.logger.debug(f"Processing sheet: {sheet.title}")
            sheet_data: dict[str, Any] = {"headers": [], "data": [], "caption": "", "key_value": False}

            # The table starts at the first row with a value: empty rows above it are layout, not its header. Its
            # first rows then say where the header is (title rows above it, two header rows, or none).
            rows = enumerate(sheet.iter_rows(), 1)
            head: list[tuple[int, tuple]] = []
            for number, row in rows:
                if head or any(not is_blank(cell.value) for cell in row):
                    head.append((number, row))
                    if len(head) >= SCAN_ROWS:
                        break
            width = max((len(row) for _, row in head), default=0)
            layout = (plain_layout if private else first_row_layout)([[cell.value for cell in row] for _, row in head], width)
            sheet_data["headers"] = list(layout.headers) if head else []
            sheet_data["caption"] = layout.caption
            sheet_data["key_value"] = layout.key_value
            self.logger.debug(
                "Extracted %d headers from row %d", len(sheet_data["headers"]),
                head[layout.header_start][0] if head else 1,
            )

            self._output.charge_cells(len(sheet_data["headers"]))
            kept = past_cap = 0
            for row_idx, row in itertools.chain(head[layout.data_start:], rows):
                if max_data_rows is not None and len(sheet_data["data"]) >= max_data_rows:
                    break
                # In a Private mode a merged cell holds its range's value: a row a merge covers is filled by it.
                filled = any(
                    (value := shown_value(cell) if private and isinstance(cell, (MergedCell, ModelMergedCell))
                     else cell.value) is not None and value != ""
                    for cell in row
                )
                if private and not filled:
                    # A styled but empty cell or merge far down keeps the sheet's extent: its empty rows are no rows
                    # of the table, and become no cells or blocks.
                    continue
                if table_cap is not None and kept >= table_cap:
                    past_cap += filled
                    continue
                kept += filled
                self._output.charge_cells(len(row))
                row_data = []

                for col_idx, cell in enumerate(row, 1):
                    # Handle merged cells
                    if isinstance(cell, (MergedCell, ModelMergedCell)):
                        cell_data = {
                            # a Private mode gives the merged range's value to every cell it covers
                            "value": shown_value(cell) if private else None,
                            "header": (
                                sheet_data["headers"][col_idx - 1]
                                if col_idx - 1 < len(sheet_data["headers"])
                                else None
                            ),
                            "row": row_idx,
                            "column": col_idx,
                            # Use utility function instead
                            "column_letter": get_column_letter(col_idx),
                            "coordinate": f"{get_column_letter(col_idx)}{row_idx}",
                            "data_type": "merged",
                            "style": {"font": {}, "fill": {}, "alignment": {}},
                        }
                    else:
                        cell_data = {
                            "value": shown_value(cell) if private else cell.value,
                            "header": (
                                sheet_data["headers"][col_idx - 1]
                                if col_idx - 1 < len(sheet_data["headers"])
                                else None
                            ),
                            "row": row_idx,
                            "column": col_idx,
                            "column_letter": cell.column_letter,
                            "coordinate": cell.coordinate,
                            "data_type": cell.data_type,
                            "style": {
                                "font": {
                                    "bold": cell.font.bold,
                                    "italic": cell.font.italic,
                                    "size": cell.font.size,
                                    "color": get_cell_font_color(cell),
                                },
                                "fill": {
                                    "background_color": get_cell_background_color(cell),
                                },
                                "alignment": {
                                    "horizontal": cell.alignment.horizontal,
                                    "vertical": cell.alignment.vertical,
                                },
                            },
                        }

                        # Add formula if present
                        if cell.data_type == "f":
                            cell_data["formula"] = cell.value

                    row_data.append(cell_data)

                sheet_data["data"].append(row_data)

            sheet_data["rows_indexed"], sheet_data["rows_total"] = kept, kept + past_cap
            self.logger.debug(f"Processed {len(sheet_data['data'])} data rows from sheet: {sheet.title}")
            return sheet_data

        except Exception as e:
            self.logger.debug(f"Error processing sheet {sheet.title}: {error_text(e)}")
            raise

    async def find_tables(self, sheet: Worksheet, llm: BaseChatModel) -> list[dict[str, Any]]:
        """Find and process all tables in a sheet with LLM-based header detection/generation"""
        try:
            self.logger.debug(f"Finding tables in sheet: {sheet.title}")
            tables = []
            visited_ranges: list[tuple[int, int, int, int]] = []

            # Pre-scan: build a set of non-empty cell positions and find the true sheet
            # extent. openpyxl frequently reports inflated max_row/max_col (e.g. 98k rows)
            # for sheets that only have ~1k rows of actual data because empty-but-styled
            # rows are counted. Iterating sheet._cells (the internal non-empty cell dict)
            # is 50-100x faster than iter_rows() for such sheets.
            # NOTE: sheet._cells is a private openpyxl implementation detail (tested with
            # openpyxl==3.1.5). It may change or be removed in future versions. The
            # getattr fallback below ensures graceful degradation to iter_rows() if the
            # attribute no longer exists.
            if isinstance(sheet, SheetModel):
                # Compact model: the extent is known without building a set of positions.
                # One synchronous pass over every cell key, so it cannot take a yield: it
                # runs on a thread.
                non_empty_positions = await asyncio.to_thread(sheet.value_positions)
                effective_max_row: int = non_empty_positions.max_row
                effective_max_col: int = non_empty_positions.max_col
            else:
                _raw_cells = getattr(sheet, '_cells', None)
                if _raw_cells is not None:
                    non_empty_positions = {
                        (r, c) for (r, c), _cell in _raw_cells.items() if _cell.value is not None
                    }
                else:
                    non_empty_positions = {
                        (cell.row, cell.column)
                        for _row in sheet.iter_rows()
                        for cell in _row
                        if cell.value is not None
                    }
                if non_empty_positions:
                    effective_max_row = max(r for r, _ in non_empty_positions)
                    effective_max_col = max(c for _, c in non_empty_positions)

            if not non_empty_positions:
                self.logger.debug(f"Sheet '{sheet.title}' has no data, skipping")
                return []

            if effective_max_row < sheet.max_row or effective_max_col < sheet.max_column:
                self.logger.debug(
                    f"Sheet '{sheet.title}': effective dimensions {effective_max_row}\u00d7{effective_max_col} "
                    f"(openpyxl reported {sheet.max_row}\u00d7{sheet.max_column})"
                )

            pacer = self._pacer

            def get_visited_range(row: int, col: int) -> tuple[int, int, int, int] | None:
                for start_row, end_row, start_col, end_col in visited_ranges:
                    if start_row <= row <= end_row and start_col <= col <= end_col:
                        return (start_row, end_row, start_col, end_col)
                return None

            async def get_table(start_row: int, start_col: int) -> dict[str, Any]:
                """Extract a table starting from (start_row, start_col) with intelligent header detection."""
                self.logger.debug(f"Extracting table starting at row={start_row}, col={start_col}")
                # Step 1: Find table boundaries (max_row, max_col)
                max_col = start_col
                for col in range(start_col, effective_max_col + 1):
                    if pacer.due():
                        await pacer.pause()
                    has_data = False
                    for r in range(start_row, effective_max_row + 1):
                        cell = sheet.cell(row=r, column=col)
                        if cell.value is not None:
                            has_data = True
                            max_col = col
                            break
                        if pacer.due():
                            await pacer.pause()
                    if not has_data:
                        break

                max_row = start_row
                for row in range(start_row+1, effective_max_row + 1):
                    if pacer.due():
                        await pacer.pause()
                    has_data = False
                    for col in range(start_col, max_col + 1):
                        cell = sheet.cell(row=row, column=col)
                        if cell.value is not None:
                            has_data = True
                            max_row = row
                            break
                        if pacer.due():
                            await pacer.pause()
                    if not has_data and row != start_row+1:
                        break

                # Step 1.5: Expand left to include additional columns
                for col in range(start_col - 1, 0, -1):  # Go left from start_col to column 1
                    if pacer.due():
                        await pacer.pause()
                    has_data = False
                    for row in range(start_row, max_row + 1):  # Check within rectangular region
                        cell = sheet.cell(row=row, column=col)
                        if cell.value is not None:
                            has_data = True
                            start_col = col  # Update start_col to include this column
                            break
                        if pacer.due():
                            await pacer.pause()
                    if not has_data:
                        break  # Found empty column, stop expanding left

                column_count = max_col - start_col + 1
                self.logger.debug(f"Table boundaries: rows [{start_row}-{max_row}], cols [{start_col}-{max_col}], column_count={column_count}")

                # Step 2: Extract first few rows for header detection
                first_rows = []
                for row_idx in range(start_row, min(start_row + MAX_HEADER_DETECTION_ROWS, max_row + 1)):
                    row_values = []
                    for col in range(start_col, max_col + 1):
                        cell = sheet.cell(row=row_idx, column=col)
                        cell_data = self._process_cell(cell, None, row_idx, col)
                        row_values.append(cell_data["value"])
                        if pacer.due():
                            await pacer.pause()
                    first_rows.append(row_values)
                # only the values are kept; the cell dicts are garbage
                self._output.release_cells(len(first_rows) * column_count)

                # Step 3: Detect headers with LLM
                detection = await self.detect_excel_headers_with_llm(first_rows, llm)
                self.logger.debug(f"Header detection result: has_headers={detection.has_headers}, num_header_rows={detection.num_header_rows}, confidence={detection.confidence}")

                # Step 4: Determine headers and data start row
                headers = []
                data_start_row = start_row

                if detection.has_headers and detection.num_header_rows == 1:
                    # Single row header - use directly
                    headers = first_rows[0] if first_rows else []
                    data_start_row = start_row + 1
                    self.logger.debug(f"Using single-row headers: {headers}")
                elif detection.has_headers and detection.num_header_rows > 1:
                    # Multi-row headers: concatenate them into single-row headers
                    multirow_headers = first_rows[:detection.num_header_rows]
                    data_start_row = start_row + detection.num_header_rows
                    self.logger.debug(f"Multi-row headers detected ({detection.num_header_rows} rows), will concatenate into single-row headers")

                    # Concatenate multi-row headers directly (no LLM)
                    headers = self._concatenate_multirow_headers(multirow_headers, column_count)
                    self.logger.debug(f"Concatenated headers: {headers}")
                else:
                    # No headers: all rows are data, generate headers from data
                    data_start_row = start_row
                    sample_start = start_row
                    self.logger.debug("No headers detected, will generate headers from data")

                    # Extract a bounded subset of rows for sampling to avoid scanning massive tables.
                    all_rows = []
                    sample_end_row = min(max_row, sample_start + EXCEL_HEADER_GENERATION_SAMPLE_SCAN_LIMIT - 1)
                    for row_idx in range(sample_start, sample_end_row + 1):
                        row_values = []
                        for col in range(start_col, max_col + 1):
                            cell = sheet.cell(row=row_idx, column=col)
                            cell_data = self._process_cell(cell, None, row_idx, col)
                            row_values.append(cell_data["value"])
                            if pacer.due():
                                await pacer.pause()
                        all_rows.append(row_values)
                    self._output.release_cells(len(all_rows) * column_count)

                    # Select representative sample rows
                    sample_rows = self._select_representative_sample_rows(all_rows, MAX_HEADER_GENERATION_ROWS)
                    self.logger.debug(f"Selected {len(sample_rows)} representative sample rows for header generation")

                    # Generate headers with LLM
                    headers = await self.generate_excel_headers_with_llm(sample_rows, column_count, llm)
                    self.logger.debug(f"Generated headers: {headers}")

                # Normalize headers to match column count
                if headers:
                    # Replace None values in existing headers
                    for i in range(len(headers)):
                        if headers[i] is None or (isinstance(headers[i], str) and not headers[i].strip()):
                            headers[i] = f"Column_{i + 1}"

                    # Pad if too short
                    if len(headers) < column_count:
                        self.logger.debug(f"Padding headers from {len(headers)} to {column_count}")
                        for i in range(len(headers) + 1, column_count + 1):
                            headers.append(f"Column_{i}")

                    # Truncate if too long (edge case)
                    elif len(headers) > column_count:
                        self.logger.warning(f"Truncating headers from {len(headers)} to {column_count}")
                        headers = headers[:column_count]

                    # Each row is keyed by its headers: a repeated one (Name, Name) would keep only the last value.
                    headers = deduplicate_headers(headers)
                    self.logger.debug(f"Normalized headers ({len(headers)} total): {headers}")

                # Handle empty headers case
                if not headers or all(h is None for h in headers):
                    return {
                        "headers": [],
                        "data": [],
                        "start_row": start_row,
                        "start_col": start_col,
                        "end_row": start_row,
                        "end_col": start_col,
                    }

                # Step 5: Build table structure once with correct headers
                total_data_rows = max(0, max_row - data_start_row + 1)
                processed_end_row = min(max_row, data_start_row + EXCEL_MAX_TABLE_ROWS_TO_INDEX - 1)

                if total_data_rows > EXCEL_MAX_TABLE_ROWS_TO_INDEX:
                    self.logger.warning(
                        f"Large Excel table detected with {total_data_rows} rows at rows [{start_row}-{max_row}]. "
                        f"Limiting indexed rows to first {EXCEL_MAX_TABLE_ROWS_TO_INDEX}."
                    )

                self._output.charge(_TABLE_BYTES + _TABLE_LIST_SLOT_BYTES * column_count)
                table_data = []
                for row_idx in range(data_start_row, processed_end_row + 1):
                    self._output.charge(self._output.table_row_bytes(column_count))
                    row_data = []
                    for col_idx, col in enumerate(range(start_col, max_col + 1)):
                        cell = sheet.cell(row=row_idx, column=col)
                        header = headers[col_idx]
                        cell_data = self._process_cell(cell, header, row_idx, col)
                        row_data.append(cell_data)
                        if pacer.due():
                            await pacer.pause()
                    table_data.append(row_data)

                return {
                    "headers": headers,
                    "data": table_data,
                    "start_row": start_row,
                    "start_col": start_col,
                    "end_row": processed_end_row,
                    "end_col": max_col,
                    "full_end_row": max_row,
                    "total_data_rows": total_data_rows,
                }

            # Find all tables in the sheet while skipping previously claimed ranges.
            row = 1
            populated_rows: set[int] | None = getattr(non_empty_positions, "rows", None)
            while row <= effective_max_row:
                if pacer.due():
                    await pacer.pause()
                if populated_rows is not None and row not in populated_rows:
                    row += 1  # no position of an empty row can start a table
                    continue
                col = 1
                while col <= effective_max_col:
                    if pacer.due():
                        await pacer.pause()
                    visited_range = get_visited_range(row, col)
                    if visited_range is not None:
                        _start_row, end_row, start_col, end_col = visited_range
                        if start_col == 1 and end_col >= effective_max_col and col == 1:
                            row = end_row + 1
                            col = 1
                            break
                        col = end_col + 1
                        continue

                    # O(1) set lookup instead of sheet.cell() creation
                    if (row, col) in non_empty_positions:
                        self.logger.debug(f"Found potential table start at ({row}, {col})")
                        table = await get_table(row, col)
                        if table["data"]:  # Only add if table has data
                            tables.append(table)
                            full_end_row = table.get("full_end_row", table["end_row"])
                            visited_ranges.append(
                                (table["start_row"], full_end_row, table["start_col"], table["end_col"])
                            )
                            self.logger.debug(f"Table added with {len(table['data'])} rows and {len(table['headers'])} columns")

                            if table["start_col"] == 1 and table["end_col"] >= effective_max_col:
                                row = full_end_row + 1
                                col = 1
                                break

                            col = table["end_col"] + 1
                            continue

                    col += 1
                else:
                    row += 1
                    continue

            self.logger.debug(f"Found {len(tables)} tables in sheet: {sheet.title}")
            return tables

        except Exception as e:
            self.logger.debug(f"Error finding tables in sheet {sheet.title}: {error_text(e)}")
            raise

    def _process_cell(self, cell: Cell | MergedCell, header: str | None, row: int, col: int) -> dict[str, Any]:
        """Process a single cell and return its data with denormalized merged cell values.

        The cell dict is charged to the output budget; callers that drop it release it."""
        self._output.charge_cells(1)
        try:
            # Check if the cell is a merged cell
            if isinstance(cell, (MergedCell, ModelMergedCell)):
                merged_value = shown_value(cell, percent=getattr(self, "_private_mode", False))

                return {
                    "value": merged_value,  # Use the top-left cell's value (formatted if datetime)
                    "header": header,
                    "row": row,
                    "column": col,
                    "column_letter": get_column_letter(col),
                    "coordinate": f"{get_column_letter(col)}{row}",
                    "data_type": "merged",
                    "style": {"font": {}, "fill": {}, "alignment": {}},
                }

            # If not a merged cell, process normally.
            # Apply datetime/time formatting if the cell contains such a value
            cell_value = shown_value(cell, percent=getattr(self, "_private_mode", False))
            if cell_value is not cell.value:
                self._output.charge_text(cell_value)

            return {
                "value": cell_value,  # Now contains formatted string for datetime values
                "header": header,
                "row": row,
                "column": col,
                "column_letter": cell.column_letter,
                "coordinate": cell.coordinate,
                "data_type": cell.data_type,
                "style": {
                    "font": {
                        "bold": cell.font.bold,
                        "italic": cell.font.italic,
                        "size": cell.font.size,
                        "color": get_cell_font_color(cell),
                    },
                    "fill": {
                        "background_color": get_cell_background_color(cell),
                    },
                    "alignment": {
                        "horizontal": cell.alignment.horizontal,
                        "vertical": cell.alignment.vertical,
                    },
                },
            }
        except Exception as e:
            self.logger.debug(f"Error processing cell at ({row}, {col}): {error_text(e)}")
            raise

    def _count_empty_values(self, row: dict[str, Any]) -> int:
        """Count the number of empty/None values in a row"""
        return sum(1 for value in row.values() if value is None or value == "")

    def _select_representative_sample_rows(
        self, data_rows: list[list[Any]], num_sample_rows: int = NUM_SAMPLE_ROWS
    ) -> list[tuple[int, list[Any], int]]:
        """
        Select representative sample rows from data by prioritizing rows with fewer empty values.

        This method selects up to num_sample_rows rows, prioritizing:
        1. Perfect rows with no empty values (stops early if enough are found)
        2. Rows with the fewest empty values as fallback

        Args:
            data_rows: List of rows (each row is a list of values)
            num_sample_rows: Number of sample rows to select (default: NUM_SAMPLE_ROWS)

        Returns:
            List of tuples (row_index, row_list, empty_count) sorted by original index
        """
        selected_rows = []
        fallback_rows = []

        for idx, row in enumerate(data_rows):
            # Count empty values in this row
            empty_count = sum(1 for value in row if value is None or (isinstance(value, str) and value.strip() == ""))

            if empty_count == 0:
                # Perfect row with no empty values
                selected_rows.append((idx, row, empty_count))
                if len(selected_rows) >= num_sample_rows:
                    break  # Early stop - found enough perfect rows
            else:
                # Keep track of best non-perfect rows as fallback
                fallback_rows.append((idx, row, empty_count))

        # If we didn't find enough perfect rows, supplement with the best fallback rows
        if len(selected_rows) < num_sample_rows:
            # Sort fallback rows by empty count (ascending), then by index
            fallback_rows.sort(key=lambda x: (x[2], x[0]))
            # Add the best fallback rows to reach the target count
            needed = num_sample_rows - len(selected_rows)
            selected_rows.extend(fallback_rows[:needed])

        # Sort by original index to maintain logical order
        selected_rows.sort(key=lambda x: x[0])

        return selected_rows

    def _convert_rows_to_strings(self, rows: list[list[Any]], num_rows: int = 4) -> list[list[str]]:
        """
        Convert multiple rows to lists of strings for LLM prompts.

        Args:
            rows: List of rows where each row is a list of values
            num_rows: Number of rows to convert (default: 4)

        Returns:
            List of converted rows, where each row is a list of strings.
            Returns empty list for rows that don't exist.
        """
        return [
            [str(v) if v is not None else "" for v in rows[i]] if i < len(rows) else []
            for i in range(num_rows)
        ]

    async def detect_excel_headers_with_llm(
        self, first_rows: list[list[Any]], llm: BaseChatModel
    ) -> ExcelHeaderDetection:
        """
        Use LLM to detect if the first row(s) contain valid headers and how many rows they span.

        Args:
            first_rows: List of first few rows as lists of values (typically 4-6 rows)
            llm: Language model instance

        Returns:
            ExcelHeaderDetection with has_headers, num_header_rows, confidence, and reasoning
        """
        self.logger.debug(f"Detecting headers with LLM for {len(first_rows)} rows")
        try:
            # Handle edge case: no rows available
            if not first_rows:
                self.logger.warning("No rows available for header detection")
                return ExcelHeaderDetection(
                    has_headers=False,
                    num_header_rows=0,
                    confidence="high",
                    reasoning="No rows available in the table"
                )

            # Build dynamic row text based on actual available rows
            rows_text_lines = []
            for i, row in enumerate(first_rows[:4], start=1):  # Show up to 4 rows
                row_str = [
                    str(_cut_for_prompt(v, _PROMPT_SAMPLE_CHARS)) if v is not None else "" for v in row
                ]
                rows_text_lines.append(f"Row {i}: {row_str}")

            rows_text = "\n".join(rows_text_lines)

            self.logger.debug("Calling LLM for header detection")
            messages = excel_header_detection_prompt.format_messages(
                rows_text=rows_text
            )

            # Use centralized utility with reflection
            parsed_response = await cached_model_call(
                KIND_EXCEL_HEADERS,
                llm=llm,
                template=excel_header_detection_prompt,
                rendered=rows_text,
                params={"flow": "detect"},
                call=lambda: invoke_with_structured_output_and_reflection(llm, messages, ExcelHeaderDetection),
                encode=lambda detected: detected.model_dump(),
                decode=ExcelHeaderDetection.model_validate,
                config_service=self.config_service,
            )

            if parsed_response is not None:
                self.logger.debug(f"LLM header detection successful: {parsed_response.reasoning}")
                # Validate num_header_rows is sensible
                if parsed_response.num_header_rows < 0:
                    parsed_response.num_header_rows = 0

                # If has_headers is True but num_header_rows is 0, correct it
                if parsed_response.has_headers and parsed_response.num_header_rows == 0:
                    parsed_response.num_header_rows = 1

                # If has_headers is False, ensure num_header_rows is 0
                if not parsed_response.has_headers:
                    parsed_response.num_header_rows = 0

                return parsed_response

            self.logger.warning("Header detection LLM call failed, defaulting to no headers")
            return ExcelHeaderDetection(
                has_headers=False,
                num_header_rows=0,
                confidence="low",
                reasoning="LLM call failed, defaulting to no headers"
            )

        except NonRetryableError:
            raise
        except Exception as e:
            self.logger.warning(f"Error in Excel header detection: {error_text(e)}, defaulting to no headers")
            return ExcelHeaderDetection(
                has_headers=False,
                num_header_rows=0,
                confidence="low",
                reasoning=f"Error occurred: {str(e)}, defaulting to no headers"
            )

    async def generate_excel_headers_with_llm(
        self, sample_rows: list[tuple[int, list[Any], int]], column_count: int, llm: BaseChatModel
    ) -> list[str]:
        """
        Generate descriptive headers from sample data using LLM.

        Used for two scenarios:
        1. No headers detected - generate from data rows
        2. Multi-row headers detected - generate from all rows including the multi-row headers

        Args:
            sample_rows: List of tuples (row_index, row_list, empty_count) from _select_representative_sample_rows
            column_count: Number of columns expected
            llm: Language model instance

        Returns:
            List of generated header names (always exactly column_count items)
        """
        self.logger.debug(f"Generating headers with LLM for {column_count} columns using {len(sample_rows)} sample rows")

        try:
            # Format sample data for display
            formatted_samples = []
            for _idx, row, _empty_count in sample_rows[:MAX_HEADER_GENERATION_ROWS]:
                formatted_row = [
                    str(_cut_for_prompt(v, _PROMPT_SAMPLE_CHARS)) if v is not None else "" for v in row
                ]
                formatted_samples.append(formatted_row)

            # Format as JSON string for prompt
            sample_data_str = json.dumps(formatted_samples, indent=2, ensure_ascii=False)

            # Initial messages
            messages = excel_header_generation_prompt.format_messages(
                sample_data=sample_data_str,
                column_count=column_count,
                sample_count=len(formatted_samples),
            )

            # Retry loop for count mismatches
            for attempt in range(MAX_HEADER_COUNT_RETRIES + 1):
                if attempt > 0:
                    self.logger.info(f"Retry attempt {attempt}/{MAX_HEADER_COUNT_RETRIES} for header generation")
                else:
                    self.logger.debug("Calling LLM for header generation (initial attempt)")

                # Use centralized utility with reflection for parse errors
                parsed_response = await cached_model_call(
                    KIND_EXCEL_HEADERS,
                    llm=llm,
                    template=excel_header_generation_prompt,
                    rendered="\n".join(str(getattr(m, "content", m)) for m in messages),
                    params={"flow": "generate", "columns": column_count},
                    call=functools.partial(invoke_with_structured_output_and_reflection, llm, messages, TableHeaders),
                    encode=lambda generated: generated.model_dump(),
                    decode=TableHeaders.model_validate,
                    cacheable=lambda generated: len(generated.headers) == column_count,
                    config_service=self.config_service,
                )

                if parsed_response is not None and parsed_response.headers:
                    generated_headers = parsed_response.headers
                    self.logger.debug(f"LLM generated {len(generated_headers)} headers (expected {column_count})")

                    # Validate header count matches column count
                    if len(generated_headers) == column_count:
                        self.logger.debug(f"Successfully generated headers matching expected column count ({column_count})")
                        return generated_headers
                    else:
                        self.logger.warning(
                            f"Header count mismatch: generated {len(generated_headers)}, expected {column_count}. "
                            f"Headers: {generated_headers}"
                        )

                        # If we have retries left, add reflection message for count correction
                        if attempt < MAX_HEADER_COUNT_RETRIES:
                            self.logger.debug("Adding reflection message to correct header count")

                            # Convert messages to list if not already
                            messages_list = list(messages)

                            # Add the failed response to context
                            failed_response = json.dumps({"headers": generated_headers}, indent=2, ensure_ascii=False)
                            messages_list.append(AIMessage(content=failed_response))

                            # Add reflection prompt
                            reflection_prompt = f"""Your previous response contained {len(generated_headers)} headers, but I need EXACTLY {column_count} headers.

Previous headers you provided: {generated_headers}

ERROR: You returned {len(generated_headers)} headers but the data has {column_count} columns.

Please correct your response:
- Analyze the sample data again carefully
- Count that there are {column_count} columns in the data
- Generate EXACTLY {column_count} headers, one for each column
- Verify your count before responding

Respond with ONLY a JSON object with EXACTLY {column_count} headers:
{{
    "headers": ["Header1", "Header2", ..., "Header{column_count}"]
}}"""

                            messages_list.append(HumanMessage(content=reflection_prompt))
                            messages = messages_list
                            continue  # Try again
                        else:
                            # Out of retries, try smart fallback
                            self.logger.warning(f"Exhausted {MAX_HEADER_COUNT_RETRIES} retries")

                else:
                    self.logger.warning("LLM returned no response or empty headers")
                    break  # Exit retry loop

            # Final fallback: generate generic headers
            self.logger.warning(f"Using generic fallback headers for {column_count} columns")
            return [f"Column_{i}" for i in range(1, column_count + 1)]

        except NonRetryableError:
            raise
        except Exception as e:
            # Generic headers stand in: an LLM outage is a WARNING, a refused model key follows the model-key gate.
            log_failure(self.logger, "excel.header_generation_failed", e, include_error_text=False, fallback="generic_headers",
                        columns=column_count)
            return [f"Column_{i}" for i in range(1, column_count + 1)]




    def _concatenate_multirow_headers(self, multirow_headers: list[list[Any]], column_count: int) -> list[str]:
        """
        Fallback method to concatenate multi-row headers with underscores.

        Args:
            multirow_headers: List of header rows
            column_count: Expected number of columns

        Returns:
            List of concatenated header strings
        """
        self.logger.debug(f"Using simple concatenation for {len(multirow_headers)} header rows")
        consolidated = []

        for col_idx in range(column_count):
            # Collect non-empty values from all header rows for this column
            parts = []
            seen = set()  # Track seen values to avoid duplicates (e.g., from merged cells)

            for header_row in multirow_headers:
                if col_idx < len(header_row):
                    value = header_row[col_idx]
                    if value is not None and str(value).strip():
                        value_str = str(value).strip()
                        # Only add if we haven't seen this value already (handles merged cells)
                        if value_str not in seen:
                            parts.append(value_str)
                            seen.add(value_str)

            # Join with underscores or use generic name if no parts
            header = "_".join(parts) if parts else f"Column_{col_idx + 1}"

            consolidated.append(header)

        return consolidated

    async def _call_llm(self, messages: list[Any]) -> AIMessage:
        """Through the LLM gateway: its cap, the provider's breaker and its 429 retries."""
        return await get_llm_gateway().invoke(  # type: ignore[no-any-return]
            self.llm,
            messages,
            provider=provider_key(self.llm),
            call_site="table_summary",
            config=get_llm_invoke_config(self.llm),
        )

    async def get_tables_in_sheet(self, sheet_name: str, llm: BaseChatModel) -> list[dict[str, Any]]:
        """Get all tables in a specific sheet with LLM-based header detection/generation

        Note: Header detection and generation is now handled in find_tables() method,
        so this method simply returns the tables with properly detected/generated headers.
        """
        self.logger.debug(f"Getting tables in sheet: {sheet_name}")
        try:
            if not self.workbook:
                raise DocumentProcessingError(
                    "Workbook not loaded",
                    details={"method": "get_tables_in_sheet"},
                )

            if sheet_name not in self.workbook.sheetnames:
                self.logger.warning(f"Sheet '{sheet_name}' not found in workbook")
                return []

            sheet = self.workbook[sheet_name]
            # find_tables now handles header detection/generation internally
            tables = await self.find_tables(sheet, llm)

            self.logger.debug(f"Retrieved {len(tables)} tables from sheet: {sheet_name}")
            return tables

        except Exception as e:
            self.logger.debug(f"Error getting tables in sheet {sheet_name}: {error_text(e)}")
            raise

    async def get_table_summary(self, table: dict[str, Any]) -> str:
        """Get a natural language summary of a specific table"""
        self.logger.debug(f"Getting summary for table with {len(table['headers'])} columns and {len(table['data'])} rows")
        try:
            # Prepare sample data
            sample_data = [
                {
                    _cut_for_prompt(cell["header"], _PROMPT_SAMPLE_CHARS): (
                        cell["value"].isoformat()
                        if isinstance(cell["value"], (datetime, time))
                        else _cut_for_prompt(cell["value"], _PROMPT_SAMPLE_CHARS)
                    )
                    for cell in row
                }
                for row in table["data"][:3]  # Use first 3 rows as sample
            ]

            # Get summary from LLM with retry
            messages = self.table_summary_prompt.format_messages(
                headers=[_cut_for_prompt(h, _PROMPT_SAMPLE_CHARS) for h in table["headers"]], sample_data=json.dumps(sample_data, indent=2, ensure_ascii=False)
            )
            truncated = False

            async def paid_summary() -> str:
                nonlocal truncated
                response = await self._call_llm(messages)
                truncated = is_truncated(response)
                # Gemini and similar return content as a list of blocks, not a string.
                text = coerce_message_content_to_text(response.content)
                if '</think>' in text:
                    text = text.split('</think>')[-1]
                return text

            summary = await cached_model_call(
                KIND_TABLE_SUMMARY,
                llm=self.llm,
                template=self.table_summary_prompt,
                rendered="\n".join(str(getattr(m, "content", m)) for m in messages),
                call=paid_summary,
                encode=lambda text: text,
                decode=str,
                cacheable=lambda text: bool(text.strip()) and not truncated,
                config_service=self.config_service,
            )
            self.logger.debug("Table summary generated")
            return summary or ""

        except NonRetryableError:
            raise
        except Exception as e:
            log_failure(
                self.logger, "table_summary.failed", e, include_error_text=False,
                level=model_key_level(classify_error(e)), parser="excel",
            )
            return fallback_table_summary(table["headers"], len(table["data"]))

    @contextmanager
    def _row_prompt_guard(self, rows_data: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
        """The rows as they go into a prompt, with their cost charged to the output budget.

        The prompt is built and copied several times (cut values, json, numbered text, messages):
        it is charged before it is built and given back once the call is made.
        """
        prompt_chars = sum(
            min(len(v), _PROMPT_ROW_VALUE_CHARS) for row in rows_data for v in row.values() if isinstance(v, str)
        )
        prompt_charge = _PROMPT_COPIES * prompt_chars
        self._output.charge(prompt_charge)
        try:
            yield [
                {
                    k: _cut_for_prompt(v, _PROMPT_ROW_VALUE_CHARS) if isinstance(v, str) else v
                    for k, v in row.items()
                }
                for row in rows_data
            ]
        finally:
            self._output.release(prompt_charge)

    async def _simple_row_text(self, row_data: dict[Any, Any]) -> str:
        """``generate_simple_row_text`` for one row, in slices with a yield between them.

        The text of a 16,000-column row is one long join; the same pieces joined by ``", "`` per slice
        give the same string, so the event loop is not held for the whole row.
        """
        if len(row_data) <= _ROW_SLICE_CELLS:
            return generate_simple_row_text(row_data)
        items = list(row_data.items())
        pieces: list[str] = []
        for start in range(0, len(items), _ROW_SLICE_CELLS):
            pieces.append(generate_simple_row_text(dict(items[start : start + _ROW_SLICE_CELLS])))
            if self._pacer.due(_ROW_SLICE_CELLS):
                await self._pacer.pause()
        return ", ".join(pieces)

    async def get_rows_text(
        self,
        rows: list[list[dict[str, Any]]],
        table_summary: str,
        *,
        retry_budget: RetryBudget | None = None,
    ) -> list[str]:
        """Convert rows into natural language text, addressing each row by its number.

        A row the model leaves out, or a batch it does not answer, gets plain ``column: value``
        text for that row alone (a short batch is split and retried first), never another row's
        description.
        """
        self.logger.debug(f"Converting {len(rows)} rows to natural language text")
        try:
            # A batch of wide rows is a lot of cells: build the dicts row by row and hand the event
            # loop back between rows. (The prompt guard that follows is a synchronous context manager
            # and cannot yield; neither can the model call's own prompt building.)
            pacer = self._pacer
            rows_data = []
            for row in rows:
                row_dict: dict[Any, Any] = {}
                # in slices, so a 16,000-column row is not one 15 ms stretch
                for start in range(0, len(row), _ROW_SLICE_CELLS):
                    for cell in row[start : start + _ROW_SLICE_CELLS]:
                        value = cell["value"]
                        row_dict[cell["header"]] = value.isoformat() if isinstance(value, (datetime, time)) else value
                    if pacer.due(_ROW_SLICE_CELLS):
                        await pacer.pause()
                rows_data.append(row_dict)
            descriptions = await describe_row_dicts(
                self.llm,
                rows_data,
                table_summary,
                self.logger,
                # The table operation hands its budget in; a direct call gets one of its own.
                budget=retry_budget or RetryBudget.for_batches(1),
                config_service=self.config_service,
                prompt_guard=self._row_prompt_guard,
                # The output budget's refusal ends the load; it is not a model failure.
                propagate=(ParseError,),
            )
            self.logger.debug(f"Generated natural language descriptions for {len(descriptions)} rows")
            return descriptions
        except Exception as e:
            self.logger.debug(f"Error converting rows to natural language text: {error_text(e)}")
            raise

    async def process_sheet_with_summaries(
        self, llm: BaseChatModel, sheet_name: str, cumulative_row_count: list[int]
    ) -> dict[str, Any] | None:
        """Process a sheet and generate all summaries and row texts
        Args:
            llm: Language model instance
            sheet_name: Name of the sheet to process
            cumulative_row_count: List with single element [count] to track cumulative rows across all tables
        """
        self.logger.debug(f"Processing sheet with summaries: {sheet_name}")
        self.llm = llm

        if not self.workbook:
            self.logger.warning(f"Workbook not loaded, cannot process sheet '{sheet_name}'")
            return None

        if sheet_name not in self.workbook.sheetnames:
            self.logger.warning(f"Sheet '{sheet_name}' not found in workbook")
            return None

        # Get threshold from environment variable (default: 1000)
        threshold = max_table_rows_for_llm()
        self.logger.debug(f"Using LLM threshold for row processing: {threshold} (cumulative count: {cumulative_row_count[0]})")

        # Get tables in the sheet
        tables = await self.get_tables_in_sheet(sheet_name, llm)
        # the tables' cell dicts live until this sheet is processed; only the row dicts and texts go on
        # Two sums over every row of every table, written as loops so a large sheet lets the
        # event loop run between rows (a row is counted by its cells, not as one unit).
        pacer = self._pacer
        table_cells = 0
        table_structures = 0
        for table in tables:
            table_structures += _TABLE_BYTES + _TABLE_LIST_SLOT_BYTES * len(table["headers"])
            for row in table["data"]:
                table_cells += len(row)
                table_structures += self._output.table_row_bytes(len(row))
                if pacer.due(len(row) or 1):
                    await pacer.pause()

        # Process each table
        processed_tables = []
        for table_idx, table in enumerate(tables, 1):
            self.logger.debug(f"Processing table {table_idx}/{len(tables)} in sheet {sheet_name}")
            # Get table summary (always use LLM)
            table_summary = await self.get_table_summary(table)

            # Add current table rows to cumulative count
            table_row_count = len(table["data"])
            cumulative_row_count[0] += table_row_count
            self.logger.debug(f"Table has {table_row_count} rows, cumulative count: {cumulative_row_count[0]}")

            # Check if cumulative count exceeds threshold
            use_llm_for_rows = cumulative_row_count[0] <= threshold

            processed_rows = []

            if use_llm_for_rows:
                self.logger.debug(f"Using LLM for row processing (under threshold of {threshold})")
                # Process rows in batches (INDEXING_TABLE_ROW_BATCH_SIZE, default 50) in parallel using LLM
                batch_size = table_row_batch_size()

                # On an update a row the stored version had keeps its text and is not sent.
                table_rows = table["data"]
                # Every pass over the rows below is paced (a wide row in slices): on a tall or wide table each is a long
                # stretch of the event loop otherwise.
                row_dicts = []
                for row in table_rows:
                    row_dict: dict[Any, Any] = {}
                    for start in range(0, len(row), _ROW_SLICE_CELLS):
                        piece = row[start : start + _ROW_SLICE_CELLS]
                        row_dict.update((cell["header"], cell["value"]) for cell in piece)
                        if pacer.due(len(piece)):
                            await pacer.pause()
                    row_dicts.append(row_dict)
                digests, row_texts = await stored_row_texts(row_dicts, pacer)
                del row_dicts  # only the digests and texts go on
                kept, pending = [], []
                for i, text in enumerate(row_texts):
                    if text is None:
                        pending.append(i)
                    else:
                        kept.append(text)
                    if pacer.due():
                        await pacer.pause()
                self._output.charge_text(*kept)
                batches = [pending[i : i + batch_size] for i in range(0, len(pending), batch_size)]

                self.logger.debug(f"Processing {len(pending)} rows in {len(batches)} batches of {batch_size}")
                table_retry_budget = RetryBudget.for_batches(len(batches))

                # Limit parallel processing to at most 10 concurrent batches
                semaphore = asyncio.Semaphore(10)

                async def limited_get_rows_text(
                    batch: list[Any],
                    _sem: asyncio.Semaphore = semaphore,
                    _ts: str = table_summary,
                    _budget: RetryBudget = table_retry_budget,
                ) -> list[str]:
                    async with _sem:
                        texts = await self.get_rows_text(batch, _ts, retry_budget=_budget)
                    # charged as the batch arrives, before the other batches' texts are gathered
                    self._output.charge_text(*texts)
                    return texts

                # Throttled tasks for all batches; wait for them all (max 10 running concurrently). A refusal by
                # the output budget (or any failure) stops the batches still running, a cancel while spawning too.
                batch_tasks = []
                try:
                    for batch in batches:
                        task = spawn_in_request(limited_get_rows_text([table_rows[j] for j in batch]))
                        batch_tasks.append((batch, task))
                        if pacer.due(len(batch)):
                            await pacer.pause()
                    task_results = await asyncio.gather(*[task for _, task in batch_tasks])
                except BaseException:
                    for _, task in batch_tasks:
                        task.cancel()
                    # Wait for them: no task is pending, and no call completes, once the error leaves.
                    await asyncio.gather(*[task for _, task in batch_tasks], return_exceptions=True)
                    raise
                self.logger.debug(f"Completed processing {len(batch_tasks)} batches with LLM")
                for (batch, _), texts in zip(batch_tasks, task_results):
                    for j, text in zip(batch, texts):
                        row_texts[j] = text
                if len(pending) < len(table_rows):
                    self.logger.debug(
                        "Table rows: %d kept from the stored version, %d described",
                        len(table_rows) - len(pending), len(pending),
                    )

                # Add processed rows to results
                for row, row_text, digest in zip(table_rows, row_texts, digests):
                    if pacer.due(len(row) or 1):
                        await pacer.pause()
                    if row and row_text is not None:
                        self._output.charge(_ROW_DICT_BASE_BYTES + _ROW_DICT_CELL_BYTES * len(row))
                        processed_rows.append(
                            {
                                "raw_data": {cell["header"]: cell["value"] for cell in row},
                                "natural_language_text": row_text,
                                "row_num": row[0]["row"],  # Include row number
                                # A row whose text is plain fallback gets no digest: the next update describes it again.
                                "row_digest": None if isinstance(row_text, PlainRowText) else digest,
                            }
                        )
            else:
                self.logger.debug(f"Using simple format for row processing (exceeded threshold of {threshold})")
                note_rows_over_budget(len(table["data"]))
                # Use simple format for rows (skip LLM)
                for row in table["data"]:
                    if pacer.due(len(row) or 1):
                        await pacer.pause()
                    if row:
                        row_data = {cell["header"]: cell["value"] for cell in row}
                        row_text = await self._simple_row_text(row_data)
                        self._output.charge_text(row_text)
                        self._output.charge(_ROW_DICT_BASE_BYTES + _ROW_DICT_CELL_BYTES * len(row))
                        processed_rows.append(
                            {
                                "raw_data": row_data,
                                "natural_language_text": row_text,
                                "row_num": row[0]["row"]  # Include row number
                            }
                        )

            self._output.charge_text(table_summary, *table["headers"])
            self._output.charge(_PROCESSED_TABLE_BYTES)
            processed_tables.append(
                {
                    "headers": table["headers"],
                    "summary": table_summary,
                    "rows": processed_rows,
                    # the table's data rows and how many of them were read (EXCEL_MAX_TABLE_ROWS_TO_INDEX)
                    "rows_total": table.get("total_data_rows", len(table["data"])),
                    "rows_indexed": len(table["data"]),
                    "location": {
                        "start_row": table["start_row"],
                        "start_col": table["start_col"],
                        "end_row": table["end_row"],
                        "end_col": table["end_col"],
                    },
                }
            )
            self.logger.debug(f"Completed processing table {table_idx} with {len(processed_rows)} rows")

        self._output.release_cells(table_cells)
        self._output.release(table_structures)
        self.logger.debug(f"Completed processing sheet {sheet_name} with {len(processed_tables)} tables")
        return {"sheet_name": sheet_name, "tables": processed_tables}

    async def get_blocks_from_workbook(self, llm: BaseChatModel) -> BlocksContainer:
        """Build a BlocksContainer with SHEET and TABLE groups and TABLE_ROW blocks.

        Mirrors the CSV blocks structure, but nests tables under sheet groups.
        """
        self.logger.debug("Building blocks from workbook")
        blocks: list[Block] = []
        block_groups: list[BlockGroup] = []

        # Initialize cumulative row count for record-level threshold checking
        cumulative_row_count = [0]

        # Iterate sheets and build hierarchy
        assert self.workbook is not None, "Workbook must be loaded before calling get_blocks_from_workbook"
        self.logger.debug(f"Processing {len(self.workbook.sheetnames)} sheets: {self.workbook.sheetnames}")
        for sheet_idx, sheet_name in enumerate(self.workbook.sheetnames, 1):
            self.logger.debug(f"Processing sheet {sheet_idx}/{len(self.workbook.sheetnames)}: {sheet_name}")
            sheet_result = await self.process_sheet_with_summaries(llm, sheet_name, cumulative_row_count)
            if sheet_result is None:
                continue

            # Create SHEET group
            sheet_group_index = len(block_groups)
            sheet_table_group_indices = []
            sheet_group = BlockGroup(
                index=sheet_group_index,
                name=sheet_result["sheet_name"],
                type=GroupType.SHEET,
                parent_index=None,
                description=None,
                table_metadata=None,
                data={
                    "sheet_name": sheet_result["sheet_name"],
                    "table_count": len(sheet_result["tables"]),
                },
                format=DataFormat.JSON,
            )
            block_groups.append(sheet_group)

            # the sheet name is written into the sheet group, every table group and every block
            self._output.charge_text(sheet_name, sheet_name)
            self._output.charge(_GROUP_BYTES)

            # Add TABLE groups under this sheet
            for table in sheet_result["tables"]:
                table_group_index = len(block_groups)
                self._output.charge_text(sheet_name)
                self._output.charge(_GROUP_BYTES)

                headers = table.get("headers", [])
                rows = table.get("rows", [])

                table_row_block_indices = []
                num_of_rows = len(rows)
                num_of_cols = len(headers) if headers else (len(rows[0]["raw_data"]) if rows else 0)
                num_of_cells = num_of_rows * num_of_cols
                table_group = BlockGroup(
                    index=table_group_index,
                    name=None,
                    type=GroupType.TABLE,
                    parent_index=sheet_group_index,
                    description=None,
                    source_group_id=None,
                    table_metadata=TableMetadata(
                        num_of_rows=num_of_rows,
                        num_of_cols=num_of_cols,
                        num_of_cells=num_of_cells,
                    ),
                    data={
                        "table_summary": table.get("summary", ""),
                        "column_headers": headers,
                        "sheet_number": sheet_idx,
                        "sheet_name": sheet_name,
                    },
                    format=DataFormat.JSON,
                )
                indexed, total = table.get("rows_indexed", 0), table.get("rows_total", 0)
                if total > indexed:
                    if getattr(self, "_private_mode", False):
                        table_group.data["table_summary"] = f"{row_cap_lead(indexed, total)} {table_group.data['table_summary']}"
                    table_group.data[ROW_CAP_KEY] = {"indexed": indexed, "total": total, "where": f"sheet {sheet_name}"}
                block_groups.append(table_group)
                sheet_table_group_indices.append(table_group_index)


                # Create TABLE_ROW blocks under this table
                for i, row in enumerate(rows):
                    if self._pacer.due():
                        await self._pacer.pause()
                    block_index = len(blocks)
                    self._output.charge_text(sheet_name)
                    self._output.charge(_BLOCK_BYTES)
                    blocks.append(
                        Block(
                            index=block_index,
                            type=BlockType.TABLE_ROW,
                            format=DataFormat.JSON,
                            data=with_row_digest(
                                {
                                    "row_natural_language_text": row.get("natural_language_text", ""),
                                    "row_number": int(row.get("row_num") or (i + 1)),
                                    "row_end_number": int(row.get("row_end_num") or row.get("row_num") or (i + 1)),
                                    "row_count": int(row.get("row_count") or 1),
                                    "sheet_number": sheet_idx,
                                    "sheet_name": sheet_name,
                                },
                                [row.get("row_digest")],
                                0,
                            ),
                            parent_index=table_group_index,
                        )
                    )
                    table_row_block_indices.append(block_index)

                # attach table children using range-based structure
                block_groups[table_group_index].children = BlockGroupChildren.from_indices(
                    block_indices=table_row_block_indices
                )

            # attach sheet children (its tables) using range-based structure
            block_groups[sheet_group_index].children = BlockGroupChildren.from_indices(
                block_group_indices=sheet_table_group_indices
            )

        self.logger.info(f"Workbook processing complete. Total: {len(blocks)} blocks, {len(block_groups)} block groups")
        return BlocksContainer(blocks=blocks, block_groups=block_groups)

