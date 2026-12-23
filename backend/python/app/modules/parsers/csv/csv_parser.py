import asyncio
import io
import json
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Any, Dict, List, Optional, TextIO, Tuple, TypeVar, Union

from langchain_core.language_models.chat_models import BaseChatModel

from app.config.configuration_service import ConfigurationService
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
from app.modules.parsers.csv import table_detection
from app.modules.parsers.csv.table_detection import DelimitedReadError, read_csv_tables
from app.modules.parsers.excel.prompt_template import (
    CSVHeaderDetection,
    TableHeaders,
    csv_header_generation_prompt,
    excel_header_detection_prompt,
    table_summary_prompt,
)
from app.modules.parsers.plain_table_layout import (
    KEY_VALUE_COLUMNS,
    ROW_CAP_KEY,
    SCAN_ROWS,
    first_row_layout,
    plain_layout,
    row_cap_lead,
    table_row_cap,
    table_summary_lead,
)
from app.modules.parsers.text_decoding import decode_text
from app.modules.pipeline.ai_mode import indexing_mode
from app.services.llm_gateway.gateway import get_llm_gateway, provider_key
from app.services.paid_cache.access import cached_model_call
from app.services.paid_cache.keys import (
    KIND_EXCEL_HEADERS,
    KIND_TABLE_SUMMARY,
)
from app.services.parsing.interface import ParseResult
from app.services.resource_governor.kinds import ParseKind
from app.utils.aimodels import INDEXING_SDK_RETRIES, coerce_message_content_to_text
from app.utils.concurrency import max_table_rows_for_llm, table_row_batch_size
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
from app.utils.logger import create_logger
from app.utils.opik import get_llm_invoke_config
from app.utils.streaming import invoke_with_structured_output_and_reflection
from app.utils.table_enrichment import (
    MAX_KEYED_ROWS,
    PlainRowText,
    RetryBudget,
    describe_row_dicts,
    fallback_table_summary,
    gather_or_cancel,
    stored_row_texts,
    tables_without_model,
    with_plain_table_summaries,
)
from app.utils.table_row_memory import with_row_digest

logger = create_logger("csv_parser")


def _cell_kind(value: Any) -> str:  # noqa: ANN401 - a raw cell (str) or a placeholder
    """number, bool, date, text or empty; a blank cell arrives as the "null" placeholder."""
    if value is None or not str(value).strip() or value == "null":
        return "empty"
    text = str(value).strip()
    if text.lower() in ("true", "false"):
        return "bool"
    try:
        float(text)
        return "number"
    except ValueError:
        pass
    try:
        datetime.fromisoformat(text)
        return "date"
    except ValueError:
        return "text"


def _column_kinds(rows: list[list[Any]], width: int) -> list[str]:
    """Each column's kind over the rows: its one non-empty kind, "mixed", or "empty"."""
    kinds = []
    for col in range(width):
        seen = {_cell_kind(row[col]) for row in rows if col < len(row)} - {"empty"}
        kinds.append(seen.pop() if len(seen) == 1 else "mixed" if seen else "empty")
    return kinds


def _same_kinds(a: list[str], b: list[str]) -> bool:
    return len(a) == len(b) and all(x == y or "empty" in (x, y) for x, y in zip(a, b))


def _same_row(a: list[Any], b: list[Any]) -> bool:
    return len(a) == len(b) and all(str(x).strip() == str(y).strip() for x, y in zip(a, b))

T = TypeVar("T")

# Module-level constants for CSV processing
NUM_SAMPLE_ROWS = 5  # Number of representative sample rows to select for header detection
DEFAULT_BATCH_SIZE = 50  # Default batch size for processing rows
MAX_CONCURRENT_BATCHES = 10  # Maximum number of concurrent batches for LLM calls
MAX_HEADER_GENERATION_ROWS = 10  # Maximum number of rows to use for header generation
MAX_SUMMARY_SAMPLE_ROWS = 10  # Maximum number of sample rows for table summary
MIN_ROWS_FOR_HEADER_ANALYSIS = 1  # Minimum number of rows required for header analysis
MAX_HEADER_DETECTION_ROWS = 10  # CSV uses 6 rows (vs Excel's 4)
# Tables of a new shape per file whose headers and summary the model decides; past it they are decided
# without the model. A file with this many differently shaped tables is rarely a table at all.
MAX_TABLES_FOR_LLM = 10


# Below this a table's rows are converted inline: the loop is shorter than the
# thread hop that would avoid it.
ROWS_WORTH_A_THREAD = 1000


async def _off_loop_if_many_rows(row_count: int, fn: Callable[..., T], *args: object) -> T:
    if row_count >= ROWS_WORTH_A_THREAD:
        return await asyncio.to_thread(fn, *args)
    return fn(*args)


def _blank_row(row: list[Any]) -> bool:
    return all(value is None or value == "" or value == "null" for value in row)


def cap_tables(tables: list[dict[str, Any]], cap: int) -> list[dict[str, Any]]:
    """``tables`` with each one's rows past its first ``cap`` data rows dropped (in place); a cut table keeps how many
    data rows it had as ``rows_total``. The data starts where the layout puts it (``plain_layout``). A blank row is no
    data row (the rows become no block): it is not counted, and the rows keep their places in the file."""
    for table in tables:
        raw = table.get("raw_rows") or []
        if not raw:
            continue
        start = plain_layout([[None if v == "null" else v for v in r] for r in raw[:SCAN_ROWS]], len(raw[0])).data_start
        filled = [i for i, row in enumerate(raw[start:], start) if not _blank_row(row)]
        if len(filled) > cap:
            table["rows_total"] = len(filled)
            table["raw_rows"] = raw[: filled[cap - 1] + 1]
    return tables


def row_cap_entry(table_idx: int, indexed: int, total: int) -> dict[str, Any]:
    return {"indexed": indexed, "total": total, "where": f"table {table_idx + 1}" if table_idx else ""}


def _utf16_without_bom(content: bytes) -> str | None:
    """'utf-16-le' or 'utf-16-be' when ``content`` (no byte-order mark) is UTF-16 text: its NULs fall on one side of
    the byte pairs, and it decodes in that order to text with no control codes."""
    sample = content[: 64 * 1024]
    sample = sample[: len(sample) // 2 * 2]
    pairs = len(sample) // 2
    odd, even = sample[1::2].count(0), sample[0::2].count(0)
    # Latin letters, digits and separators put a NUL in most pairs, always on the same side.
    if max(odd, even) < 0.25 * pairs or min(odd, even) > 0.02 * pairs:
        return None
    for codec in ("utf-16-le", "utf-16-be") if odd >= even else ("utf-16-be", "utf-16-le"):
        try:
            text = sample.decode(codec)
        except UnicodeDecodeError:
            continue
        if not any(ch < " " and ch not in "\t\r\n" for ch in text):
            return codec
    return None


def delimited_text(content: bytes, extension: str, *, private: bool = False) -> str:
    """The text of a file named as delimited text, or a refusal that fails the same way on every attempt.

    Binary bytes (a workbook, a PDF) are refused: read as text they have no rows, and the record would end empty
    with no reason. UTF-16 with no byte-order mark is read in a Private AI mode, and refused with an encoding reason
    elsewhere (it used to be indexed as garbage). Any other text is decoded as before."""
    from app.modules.parsers.text.capped_text import is_binary
    from app.services.parsing.interface import UnreadableFileError
    from app.utils.user_errors import binary_text_file, text_encoding_not_read

    if content and b"\x00" in content[: 64 * 1024] and not content.startswith((b"\xff\xfe", b"\xfe\xff")):
        codec = _utf16_without_bom(content)
        if codec is not None:
            if private:
                return content[: len(content) // 2 * 2].decode(codec, errors="replace")
            raise UnreadableFileError(extension, text_encoding_not_read(extension))
    if content and is_binary(content):
        raise UnreadableFileError(extension, binary_text_file(extension))
    return decode_text(content)


def _simple_row_blocks(
    rows: list[dict[str, Any]],
    line_numbers: list[int],
    first_index: int,
    table_group_index: int,
) -> list[Block]:
    """Row blocks in "column: value" form, for tables too large to describe with the LLM."""
    return [
        Block(
            index=first_index + idx,
            type=BlockType.TABLE_ROW,
            format=DataFormat.JSON,
            data={
                "row_natural_language_text": generate_simple_row_text(row),
                "row_number": line_numbers[idx] if idx < len(line_numbers) else idx + 1,
            },
            parent_index=table_group_index,
        )
        for idx, row in enumerate(rows)
    ]


class CSVParser:
    def __init__(
        self, config_service: ConfigurationService, delimiter: str = ",", quotechar: str = '"', encoding: str = "utf-8"
    ) -> None:
        """
        Initialize the CSV parser with configurable parameters.

        Args:
            delimiter: Character used to separate fields (default: comma)
            quotechar: Character used for quoting fields (default: double quote)
            encoding: File encoding (default: utf-8)
        """
        self.delimiter = delimiter
        self.quotechar = quotechar
        self.encoding = encoding
        self.table_summary_prompt = table_summary_prompt
        self.excel_header_detection_prompt = excel_header_detection_prompt
        self.csv_header_generation_prompt = csv_header_generation_prompt
        self.config_service = config_service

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
            plain = await tables_without_model(config)
            # The org's mode, not the table-summary setting: a cloud org may turn table summaries off too.
            private = (await indexing_mode()).private
            text = delimited_text(content, record_name.rsplit(".", 1)[-1] if "." in record_name else "csv", private=private)
            llm = None
            if not plain:
                llm, _ = await get_llm_for_role(
                    self.config_service, "indexing", reasoning_effort="low", sdk_retries=INDEXING_SDK_RETRIES,
                )

            if parse_pool.should_offload(len(content)):
                tables = await self.read_tables_in_worker(text, record_name, **({"sniff": True} if private else {}))
            else:
                try:
                    # Sync CSV scan; keep large files off the event loop.
                    # the sniff only in a Private mode: the cloud call stays as it was
                    all_rows = await asyncio.to_thread(self.read_raw_rows, io.StringIO(text), *((True,) if private else ()))
                except Exception as e:
                    logger.warning("Could not read rows from CSV %s: %s", record_name, error_text(e))
                    all_rows = None
                # Detect multiple tables
                tables = await asyncio.to_thread(self.find_tables_in_csv, all_rows) if all_rows else None

            if tables is None:
                return ParseResult(
                    block_container=BlocksContainer(blocks=[], block_groups=[]),
                    metadata={
                        "record_name": record_name,
                    },
                )

            # A Private mode indexes the first rows of a very long table.
            if private:
                cap_tables(tables, table_row_cap())
            if llm is None:
                block_containers = self.build_plain_blocks(tables, private=private)
            else:
                block_containers = await self.get_blocks_from_csv_with_multiple_tables(tables, llm)

            return ParseResult(
                block_container=block_containers,
                metadata={
                    "record_name": record_name,
                },
            )

    def build_plain_blocks(self, tables: list[dict[str, Any]], *, private: bool = True) -> BlocksContainer:
        """Every row of ``tables`` as plain text with its headers, with no model call and a table summary written
        without the model: for an org whose AI mode turns table summaries off. ``private``: read the header with the
        Private modes' layout rules; a cloud org reads its first row as the header, as before."""
        return with_plain_table_summaries(
            self._build_basic_block_container_from_tables(tables, max_rows=sys.maxsize, private=private)
        )

    async def parse_to_blocks_lightweight(
        self,
        content: bytes,
        max_rows: int = 500,
        *,
        private: bool = False,
    ) -> BlocksContainer:
        """Parse CSV/TSV bytes into blocks without LLM enrichment.

        Assumes the first non-empty row of each detected table is a header row; ``private`` (a Private AI mode)
        reads the header from the layout and another separator in a comma file, as indexing does.
        Caps data rows at ``max_rows`` across all tables to keep chat context bounded.
        """
        all_rows = await asyncio.to_thread(
            self.read_raw_rows, io.StringIO(decode_text(content)), *((True,) if private else ())
        )

        if not all_rows:
            return BlocksContainer(blocks=[], block_groups=[])

        tables = await asyncio.to_thread(self.find_tables_in_csv, all_rows)
        return self._build_basic_block_container_from_tables(tables, max_rows=max_rows, private=private)

    async def read_tables_in_worker(
        self, content: bytes | str, record_name: str, *, sniff: bool = False,
    ) -> list[dict[str, Any]] | None:
        """Rows and table boundaries, read in a parse worker process.

        ``csv.reader`` holds the GIL for the whole file and table detection is
        a Python loop over every cell, so neither leaves the event loop free
        when run in a thread. ``None`` when the file is empty or unreadable.
        """
        try:
            return await parse_pool.submit(
                read_csv_tables, content, self.delimiter, self.quotechar, sniff,
                label=record_name, size=len(content), kind=ParseKind.CSV,
            )
        except DelimitedReadError as e:
            logger.warning("Could not read rows from CSV %s: %s", record_name, error_text(e))
            return None

    def _build_basic_block_container_from_tables(
        self,
        tables: List[Dict[str, Any]],
        max_rows: int = 500,
        *,
        private: bool = False,
    ) -> BlocksContainer:
        """Build TABLE → TABLE_ROW blocks from detected CSV tables without LLM calls."""
        blocks: List[Block] = []
        block_groups: List[BlockGroup] = []
        rows_emitted = 0

        for table_idx, table in enumerate(tables):
            if rows_emitted >= max_rows:
                break

            raw_rows = table.get("raw_rows") or []
            if not raw_rows:
                continue

            column_count = len(raw_rows[0])
            if column_count <= 0:
                continue

            # Lightweight path: in a Private mode the header is where the table's first rows put it (title rows
            # above it, two header rows, or none in a key-value file); elsewhere it is the first row.
            layout = (plain_layout if private else first_row_layout)(
                [[None if v == "null" else v for v in row] for row in raw_rows[:SCAN_ROWS]], column_count
            )
            headers = [
                (v if v and v != "null" else f"Column_{i + 1}")
                for i, v in enumerate(layout.headers)
            ]
            # Pad/truncate to column_count.
            if len(headers) < column_count:
                headers.extend(f"Column_{i + 1}" for i in range(len(headers), column_count))
            headers = KEY_VALUE_COLUMNS if layout.key_value else deduplicate_headers(headers[:column_count])
            caption = layout.caption

            data_rows = raw_rows[layout.data_start:]
            remaining = max_rows - rows_emitted
            data_rows = data_rows[:remaining]
            start_row = int(table.get("start_row") or 1)

            tg_idx = len(block_groups)
            block_groups.append(
                BlockGroup(
                    index=tg_idx,
                    name=caption or None,
                    type=GroupType.TABLE,
                    parent_index=None,
                    table_metadata=TableMetadata(
                        num_of_rows=len(data_rows),
                        num_of_cols=column_count,
                        num_of_cells=len(data_rows) * column_count,
                    ),
                    data={
                        # the title rows say what the table is; the plain summary follows them (written below)
                        "table_summary": caption,
                        "column_headers": headers,
                        "table_number": table_idx + 1,
                    },
                    format=DataFormat.JSON,
                )
            )

            row_indices: List[int] = []
            for idx, row in enumerate(data_rows):
                if layout.key_value:
                    label = row[0] if row and row[0] not in ("", "null") else KEY_VALUE_COLUMNS[0]
                    row_dict = {label: self._parse_value(row[1]) if len(row) > 1 else None}
                else:
                    row_dict = {
                        headers[i]: self._parse_value(row[i]) if i < len(row) else None
                        for i in range(column_count)
                    }
                # Skip entirely empty rows; a key-value row whose label is filled keeps the label ("Notes,").
                if all(value is None or value == "" or value == "null" for value in row_dict.values()) and not (
                    layout.key_value and row and row[0] not in ("", "null")
                ):
                    continue

                bi = len(blocks)
                line_number = start_row + layout.data_start + idx  # past the caption and header rows
                blocks.append(
                    Block(
                        index=bi,
                        type=BlockType.TABLE_ROW,
                        format=DataFormat.JSON,
                        data={
                            "row_natural_language_text": generate_simple_row_text(row_dict),
                            "row_number": line_number,
                            "row_end_number": line_number,
                            "row_count": 1,
                        },
                        parent_index=tg_idx,
                    )
                )
                row_indices.append(bi)

            block_groups[tg_idx].children = BlockGroupChildren.from_indices(
                block_indices=row_indices
            )
            # Update metadata with actual emitted row count (after empty-row skips).
            if block_groups[tg_idx].table_metadata is not None:
                block_groups[tg_idx].table_metadata.num_of_rows = len(row_indices)
                block_groups[tg_idx].table_metadata.num_of_cells = (
                    len(row_indices) * column_count
                )
            rows_emitted += len(row_indices)
            total = int(table.get("rows_total") or len(row_indices))
            lead = table_summary_lead(caption, len(row_indices), total)
            if lead:
                block_groups[tg_idx].data["table_summary"] = (
                    f"{lead} {fallback_table_summary(headers, len(row_indices))}"
                )
            if total > len(row_indices):
                block_groups[tg_idx].data[ROW_CAP_KEY] = row_cap_entry(table_idx, len(row_indices), total)

        logger.debug(
            "Lightweight CSV parsing complete: %d blocks, %d block groups (max_rows=%d)",
            len(blocks),
            len(block_groups),
            max_rows,
        )
        return BlocksContainer(blocks=blocks, block_groups=block_groups)

    def _parse_value(self, value: str) -> int | float | bool | str | None:
        """
        Parse a string value into its appropriate Python type.

        Args:
            value: String value to parse

        Returns:
            Parsed value as the appropriate type (int, float, bool, or string)
        """

        # Try to convert to boolean
        if value.lower() in ("true", "false"):
            return value.lower() == "true"

        # Try to convert to integer
        try:
            return int(value)
        except ValueError:
            pass

        # Try to convert to float
        try:
            return float(value)
        except ValueError:
            pass

        # Return as string if no other type matches
        return value

    def _count_empty_values(self, row: Dict[str, Any]) -> int:
        """Count the number of empty/None values in a row"""
        return sum(1 for value in row.values() if value is None or value == "")

    def _select_representative_sample_rows(
        self, raw_rows: List[List[Any]]
    ) -> List[List[Any]]:
        """
        Select representative sample rows from CSV data by prioritizing rows with fewer empty values.

        This method selects up to num_sample_rows rows, prioritizing:
        1. Perfect rows with no empty values (stops early if enough are found)
        2. Rows with the fewest empty values as fallback

        Args:
            csv_result: List of dictionaries representing CSV rows
            num_sample_rows: Number of sample rows to select (default: 5)

        Returns:
            List of tuples (row_index, row_dict, empty_count) sorted by original index
        """
        selected_rows = []
        fallback_rows = []

        for idx, row in enumerate(raw_rows):
            empty_count = sum(1 for value in row if value == "null")

            if empty_count == 0:
                # Perfect row with no empty values
                selected_rows.append((idx, row, empty_count))
                if len(selected_rows) >= MAX_HEADER_GENERATION_ROWS:
                    break  # Early stop - found enough perfect rows
            else:
                # Keep track of best non-perfect rows as fallback
                fallback_rows.append((idx, row, empty_count))

        # If we didn't find enough perfect rows, supplement with the best fallback rows
        if len(selected_rows) < MAX_HEADER_GENERATION_ROWS:
            # Sort fallback rows by empty count (ascending), then by index
            fallback_rows.sort(key=lambda x: (x[2], x[0]))
            # Add the best fallback rows to reach the target count
            needed = MAX_HEADER_GENERATION_ROWS - len(selected_rows)
            selected_rows.extend(fallback_rows[:needed])

        # Sort by original index to maintain logical order
        selected_rows.sort(key=lambda x: x[0])

        return [row for _, row, _ in selected_rows]

    def read_raw_rows(self, file_stream: TextIO, sniff: bool = False) -> List[List[str]]:  # noqa: FBT001, FBT002 - passed positionally to a thread or worker
        """
        Read CSV as raw list of lists without any processing.

        Args:
            file_stream: An opened file stream containing CSV data

        Returns:
            List of rows, where each row is a list of string values
        """
        return table_detection.read_raw_rows(file_stream, self.delimiter, self.quotechar, sniff)

    def _is_empty_row(self, row: List[Any], start_col: Optional[int] = None, end_col: Optional[int] = None) -> bool:
        """
        Check if all values in a row (or a range within the row) are None/empty.

        Args:
            row: List of values (can be strings or None)
            start_col: Optional starting column index (inclusive, 0-based)
            end_col: Optional ending column index (inclusive, 0-based)

        Returns:
            True if all values in the row (or specified range) are empty/None, False otherwise
        """
        if not row:
            return True

        # If range is specified, check only that range
        if start_col is not None and end_col is not None:
            values_to_check = row[start_col:end_col + 1] if start_col < len(row) else []
        elif start_col is not None:
            values_to_check = row[start_col:] if start_col < len(row) else []
        elif end_col is not None:
            values_to_check = row[:end_col + 1]
        else:
            values_to_check = row

        return all(
            value is None or (isinstance(value, str) and value.strip() == "")
            for value in values_to_check
        )


    def _get_table(
        self,
        all_rows: list[list[Any]],
        start_row: int,
        start_col: int,
        visited_cells: set,
        max_cols: int
    ) -> dict[str, Any]:
        """Extract the table starting at (start_row, start_col). See ``table_detection.get_table``."""
        return table_detection.get_table(all_rows, start_row, start_col, visited_cells, max_cols)

    def find_tables_in_csv(self, all_rows: list[list[Any]]) -> list[dict[str, Any]]:
        """Find every table in the rows. See ``table_detection.find_tables``."""
        return table_detection.find_tables(all_rows)

    async def _call_llm(self, llm: BaseChatModel, messages: list[Any]) -> Union[str, dict, list]:
        """Through the LLM gateway: its cap, the provider's breaker and its 429 retries."""
        return await get_llm_gateway().invoke(
            llm,
            messages,
            provider=provider_key(llm),
            call_site="table_summary",
            config=get_llm_invoke_config(llm),
        )


    def _concatenate_multirow_headers(
        self, multirow_headers: List[List[Any]], column_count: int
    ) -> List[str]:
        """
        Concatenate multi-row headers with underscores (same logic as Excel parser).

        Args:
            multirow_headers: List of header rows
            column_count: Expected number of columns

        Returns:
            List of concatenated header strings
        """
        logger.debug(f"Concatenating {len(multirow_headers)} header rows")
        consolidated = []

        for col_idx in range(column_count):
            # Collect non-empty values from all header rows for this column
            parts = []
            seen = set()  # Track seen values to avoid duplicates

            for header_row in multirow_headers:
                if col_idx < len(header_row):
                    value = header_row[col_idx]
                    if value not in seen and value != "null":
                        parts.append(value)
                        seen.add(value)

            # Join with underscores or use generic name if no parts
            if parts:
                header = parts[-1]
            else:
                header = f"Column_{col_idx + 1}"

            consolidated.append(header)

        return consolidated

    async def process_table_with_header_info(
        self,
        raw_rows: List[List[Any]],
        detection: CSVHeaderDetection,
        start_row: int,
        llm: BaseChatModel
    ) -> Tuple[List[Dict[str, Any]], List[int]]:
        """
        Unified processing path for all header scenarios.
        Handles single-row, multi-row, and no-header cases in one method.

        Args:
            raw_rows: All table rows without header assumptions
            detection: Header detection result from LLM
            start_row: Starting line number (1-based)
            llm: Language model for header generation if needed

        Returns:
            Tuple of (csv_result, line_numbers)
        """
        if not raw_rows:
            return ([], [])

        column_count = len(raw_rows[0]) if raw_rows else 0

        if detection.has_headers and detection.num_header_rows == 1:
            # Scenario 1: Single-row headers
            headers = [v if v != "null" else f"Column_{i+1}" for i, v in enumerate(raw_rows[0])]

            data_rows = raw_rows[1:]
            data_start_line = start_row + 1

        elif detection.has_headers and detection.num_header_rows > 1:
            # Scenario 2: Multi-row headers - concatenate them
            header_rows = raw_rows[:detection.num_header_rows]
            headers = self._concatenate_multirow_headers(header_rows, column_count)
            data_rows = raw_rows[detection.num_header_rows:]
            data_start_line = start_row + detection.num_header_rows

        else:
            # Scenario 3: No headers - generate them using smart sampling
            logger.debug("No headers detected, generating with smart sampling")

            if len(raw_rows) > MAX_HEADER_GENERATION_ROWS:
                sample_rows = self._select_representative_sample_rows(raw_rows)
            else:
                sample_rows = raw_rows

            headers = await self.generate_headers_with_llm(sample_rows, column_count, llm)
            data_rows = raw_rows
            data_start_line = start_row


        headers = deduplicate_headers(headers)

        # A Python loop over every cell: seconds for a large table. In a thread
        # the interpreter hands the GIL back every few milliseconds, where
        # inline it held the event loop until the last row.
        return await _off_loop_if_many_rows(
            len(data_rows), self._rows_to_dicts, data_rows, headers, column_count, data_start_line
        )

    def _deterministic_header_rows(self, raw_rows: list[list[Any]]) -> int:
        """1 when the first row reads as a header without asking the model: there are rows under it, and
        each of its cells is text (a blank cell, the "null" placeholder, a number or a date is not a header)."""
        # shortcut: a first row of text over rows of text reads as a header too; past MAX_TABLES_FOR_LLM only.
        return int(len(raw_rows) > 1 and all(_cell_kind(v) == "text" for v in raw_rows[0]))

    def _rows_to_dicts(
        self,
        data_rows: list[list[Any]],
        headers: list[str],
        column_count: int,
        data_start_line: int,
    ) -> tuple[list[dict[str, Any]], list[int]]:
        csv_result = []
        line_numbers = []

        for idx, row in enumerate(data_rows):

            # Create dictionary with parsed values
            row_dict = {
                headers[i]: self._parse_value(row[i])
                for i in range(column_count)
            }

            # Skip entirely empty rows
            if not all(value == "null" for value in row_dict.values()):
                csv_result.append(row_dict)
                line_numbers.append(data_start_line + idx)

        return (csv_result, line_numbers)

    async def detect_headers_with_llm(
        self, first_rows: List[List[Any]], llm: BaseChatModel
    ) -> CSVHeaderDetection:
        """
        Use LLM to detect if the first row contains valid headers and how many header rows exist.

        Args:
            first_rows: List of first 6 rows as lists of values
            llm: Language model instance

        Returns:
            CSVHeaderDetection object with has_headers, num_header_rows, confidence, and reasoning
        """
        try:
            if len(first_rows) < MIN_ROWS_FOR_HEADER_ANALYSIS:
                return CSVHeaderDetection(
                    has_headers=False,
                    num_header_rows=0,
                    confidence="low",
                    reasoning="Not enough rows to analyze, defaulting to no headers"
                )

            # Format rows for prompt (same format as Excel parser)
            rows_text_lines = []
            for i, row in enumerate(first_rows, start=1):
                rows_text_lines.append(f"Row {i}: {row}")

            rows_text = "\n".join(rows_text_lines)

            logger.debug("Calling LLM for CSV header detection using Excel prompt")
            messages = self.excel_header_detection_prompt.format_messages(
                rows_text=rows_text
            )

            # Use centralized utility with reflection
            parsed_response = await cached_model_call(
                KIND_EXCEL_HEADERS,
                llm=llm,
                template=self.excel_header_detection_prompt,
                rendered=rows_text,
                params={"flow": "csv_detect"},
                call=lambda: invoke_with_structured_output_and_reflection(llm, messages, CSVHeaderDetection),
                encode=lambda detected: detected.model_dump(),
                decode=CSVHeaderDetection.model_validate,
                config_service=self.config_service,
            )

            if parsed_response is not None:
                # Validate and normalize the response
                if parsed_response.confidence == "high":
                # If has_headers=True but num_header_rows=0, correct to num_header_rows=1
                    if parsed_response.has_headers and parsed_response.num_header_rows == 0:
                        logger.warning("LLM returned has_headers=True but num_header_rows=0, correcting to 1")
                        parsed_response.num_header_rows = 1

                    # If has_headers=False, ensure num_header_rows=0
                    if not parsed_response.has_headers and parsed_response.num_header_rows > 0:
                        logger.warning(f"LLM returned has_headers=False but num_header_rows={parsed_response.num_header_rows}, correcting to 0")
                        parsed_response.num_header_rows = 0

                    return parsed_response

            # Fallback: assume single-row headers exist if LLM fails
            logger.warning("Header detection LLM call failed, defaulting to no headers")
            return CSVHeaderDetection(
                has_headers=False,
                num_header_rows=0,
                confidence="low",
                reasoning="LLM call failed, defaulting to no headers"
            )

        except NonRetryableError:
            raise
        except Exception as e:
            logger.warning(f"Error in header detection: {error_text(e)}, defaulting to no headers")
            return CSVHeaderDetection(
                has_headers=False,
                num_header_rows=0,
                confidence="low",
                reasoning=f"Error occurred: {str(e)}, defaulting to no headers"
            )

    async def generate_headers_with_llm(
        self, sample_data: List[List[Any]], column_count: int, llm: BaseChatModel
    ) -> List[str]:
        """
        Generate descriptive headers from data samples using LLM.

        Args:
            sample_data: List of data rows (each row is a list of values)
            column_count: Number of columns expected
            llm: Language model instance

        Returns:
            List of generated header names
        """
        try:

            # Format as JSON string for prompt
            sample_data_str = json.dumps(sample_data, indent=2)
            sample_count = len(sample_data)
            messages = self.csv_header_generation_prompt.format_messages(
                sample_data=sample_data_str,
                column_count=column_count,
                sample_count=sample_count,
            )

            # Use centralized utility with reflection
            parsed_response = await cached_model_call(
                KIND_EXCEL_HEADERS,
                llm=llm,
                template=self.csv_header_generation_prompt,
                rendered="\n".join(str(getattr(m, "content", m)) for m in messages),
                params={"flow": "csv_generate", "columns": column_count},
                call=lambda: invoke_with_structured_output_and_reflection(llm, messages, TableHeaders),
                encode=lambda generated: generated.model_dump(),
                decode=TableHeaders.model_validate,
                cacheable=lambda generated: len(generated.headers) == column_count,
                config_service=self.config_service,
            )

            if parsed_response is not None and parsed_response.headers:
                generated_headers = parsed_response.headers

                # Validate header count matches column count
                if len(generated_headers) == column_count:
                    return generated_headers
                else:
                    logger.warning(
                        f"Generated header count ({len(generated_headers)}) doesn't match "
                        f"column count ({column_count}), using fallback headers"
                    )

            # Fallback: generate generic headers
            logger.warning("Header generation LLM call failed, using generic headers")
            return [f"Column_{i+1}" for i in range(column_count)]

        except NonRetryableError:
            raise
        except Exception as e:
            logger.warning(f"Error in header generation: {error_text(e)}, using generic headers")
            return [f"Column_{i+1}" for i in range(column_count)]

    async def get_table_summary(self, llm, rows: List[Dict[str, Any]]) -> str:
        """Get table summary from LLM"""
        try:
            headers = list(rows[0].keys())
            sample_data = [
                {
                    key: (value.isoformat() if isinstance(value, datetime) else value)
                    for key, value in row.items()
                }
                for row in rows[:MAX_SUMMARY_SAMPLE_ROWS]
            ]
            messages = self.table_summary_prompt.format_messages(
                sample_data=json.dumps(sample_data, indent=2),headers=headers
            )
            truncated = False

            async def paid_summary() -> str:
                nonlocal truncated
                response = await self._call_llm(llm, messages)
                truncated = is_truncated(response)
                # Handle response - it could be a message object with .content or a string
                # Use getattr to safely access .content attribute
                content = getattr(response, 'content', None)  # type: ignore
                if content is not None:
                    # Gemini and similar return content as a list of blocks, not a string.
                    text = coerce_message_content_to_text(content)
                    if '</think>' in text:
                        text = text.split('</think>')[-1]
                    return text
                if isinstance(response, str):
                    if '</think>' in response:
                        return response.split('</think>')[-1]
                    return response
                # Fallback for dict/list responses
                return str(response)

            summary = await cached_model_call(
                KIND_TABLE_SUMMARY,
                llm=llm,
                template=self.table_summary_prompt,
                rendered="\n".join(str(getattr(m, "content", m)) for m in messages),
                call=paid_summary,
                encode=lambda text: text,
                decode=str,
                cacheable=lambda text: bool(text.strip()) and not truncated,
                config_service=self.config_service,
            )
            return summary or ""
        except NonRetryableError:
            raise
        except Exception as e:
            log_failure(
                logger, "table_summary.failed", e, include_error_text=False,
                level=model_key_level(classify_error(e)), parser="csv",
            )
            return fallback_table_summary(list(rows[0].keys()) if rows else [], len(rows))

    async def get_rows_text(
        self,
        llm,
        rows: List[Dict[str, Any]],
        table_summary: str,
        batch_size: Optional[int] = None,
        *,
        retry_budget: Optional[RetryBudget] = None,
    ) -> list[str]:
        """Convert rows into natural language text in batches, addressing each row by its number.

        A row the model leaves out, or a batch it does not answer, gets plain ``column: value``
        text for that row alone (a short batch is split and retried first), never another row's
        description.
        """
        batch_size = min(batch_size or table_row_batch_size(), MAX_KEYED_ROWS)
        # The table operation hands its budget in; a direct call gets one of its own. It is never
        # parser state: the parsing service shares one CSVParser between documents in flight.
        budget = retry_budget or RetryBudget.for_batches(-(-len(rows) // batch_size))
        processed_texts: list[str] = []

        for i in range(0, len(rows), batch_size):
            rows_data = [
                {
                    key: (value.isoformat() if isinstance(value, datetime) else value)
                    for key, value in row.items()
                }
                for row in rows[i : i + batch_size]
            ]
            processed_texts.extend(
                await describe_row_dicts(
                    llm, rows_data, table_summary, logger, budget=budget, config_service=self.config_service
                )
            )

        return processed_texts

    def convert_table_to_dict(self, table: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[int]]:
        """
        Convert a table (with headers and data rows as lists) to dictionary format.

        Args:
            table: Table dictionary with headers and data

        Returns:
            Tuple of (data, line_numbers) where:
            - data: List of dictionaries where keys are column headers
            - line_numbers: List of line numbers (1-based)
        """
        headers = table["headers"]
        data_rows = table["data"]
        start_row = table["start_row"]

        # Generate placeholder names for empty headers and handle duplicates
        seen = {}
        processed_headers = []
        for i, col in enumerate(headers, start=1):
            # Get base name
            base_name = str(col).strip() if col and str(col).strip() else f"Column_{i}"

            # Handle duplicates by adding numeric suffix
            if base_name in seen:
                seen[base_name] += 1
                unique_name = f"{base_name}_{seen[base_name]}"
            else:
                seen[base_name] = 0
                unique_name = base_name

            processed_headers.append(unique_name)

        # Convert rows to dictionaries
        data = []
        line_numbers = []

        for idx, row in enumerate(data_rows):
            # Pad row if shorter than headers, or truncate if longer
            padded_row = row + [""] * (len(processed_headers) - len(row)) if len(row) < len(processed_headers) else row[:len(processed_headers)]

            # Create dictionary with parsed values
            cleaned_row = {
                processed_headers[i]: self._parse_value(padded_row[i])
                for i in range(len(processed_headers))
            }

            # Skip rows where all values are None
            if not all(value is None for value in cleaned_row.values()):
                line_numbers.append(start_row + idx + 1)  # +1 because data starts after header
                data.append(cleaned_row)

        return (data, line_numbers)

    async def get_blocks_from_csv_with_multiple_tables(
        self,
        tables: List[Dict[str, Any]],
        llm: BaseChatModel
    ) -> BlocksContainer:
        """
        Process multiple tables from CSV and create BlocksContainer.

        Args:
            tables: List of table dictionaries from find_tables_in_csv()
            llm: Language model instance

        Returns:
            BlocksContainer with multiple TABLE BlockGroups
        """
        blocks: List[Block] = []
        block_groups: List[BlockGroup] = []

        # Get threshold from environment variable (default: 1000)
        threshold = max_table_rows_for_llm()

        # Track cumulative row count at record level
        cumulative_row_count = 0
        # The last table whose headers were decided, and how many the model decided.
        decided: dict[str, Any] | None = None
        tables_for_llm = 0

        # Process each table independently
        for table_idx, table in enumerate(tables):
            raw_rows = table["raw_rows"]

            if not raw_rows:
                continue

            width = len(raw_rows[0])
            shape = (table.get("start_col"), width)
            same_place = decided is not None and decided["shape"] == shape
            repeated_header = same_place and decided["header_row"] is not None and _same_row(raw_rows[0], decided["header_row"])
            # A repeated header row, or rows of the same kinds in the same columns: the table before it, split by
            # blank rows, so its headers and summary hold. Anything else is a table of its own. Kinds alone say little
            # of text-only columns under a header of their own: such a block may be another table whose first row is
            # its header, so it is judged afresh unless the cap leaves nothing else to do.
            kinds_decide = same_place and (
                decided["typed"] or decided["header_rows"] == 0 or tables_for_llm >= MAX_TABLES_FOR_LLM
            )
            reused = repeated_header or (
                kinds_decide and _same_kinds(_column_kinds(raw_rows[:MAX_HEADER_DETECTION_ROWS], width), decided["kinds"])
            )
            if reused:
                skip = 1 if repeated_header else 0
                csv_result, line_numbers = await _off_loop_if_many_rows(
                    len(raw_rows), self._rows_to_dicts, raw_rows[skip:], decided["headers"], width, table["start_row"] + skip
                )
                logger.debug(f"Table {table_idx + 1}: same shape as table {decided['index'] + 1}, its headers reused")
            else:
                by_model = tables_for_llm < MAX_TABLES_FOR_LLM
                if by_model:
                    tables_for_llm += 1
                    detection = await self.detect_headers_with_llm(raw_rows[:MAX_HEADER_DETECTION_ROWS], llm)
                    logger.debug(f"Table {table_idx + 1}: has_headers={detection.has_headers}, num_header_rows={detection.num_header_rows}")
                    csv_result, line_numbers = await self.process_table_with_header_info(
                        raw_rows, detection, table["start_row"], llm
                    )
                    header_rows = detection.num_header_rows if detection.has_headers else 0
                else:
                    header_rows = self._deterministic_header_rows(raw_rows)
                    headers = (
                        deduplicate_headers(list(raw_rows[0])) if header_rows
                        else [f"Column_{i + 1}" for i in range(width)]
                    )
                    csv_result, line_numbers = await _off_loop_if_many_rows(
                        len(raw_rows), self._rows_to_dicts, raw_rows[header_rows:], headers, width, table["start_row"] + header_rows
                    )
                    logger.debug(f"Table {table_idx + 1}: past {MAX_TABLES_FOR_LLM} tables, headers decided without the model")
                if csv_result:
                    kinds = _column_kinds(raw_rows[header_rows:header_rows + MAX_HEADER_DETECTION_ROWS], width)
                    decided = {
                        "index": table_idx,
                        "shape": shape,
                        "header_rows": header_rows,
                        "header_row": raw_rows[0] if header_rows == 1 else None,
                        "headers": list(csv_result[0].keys()),
                        "kinds": kinds,
                        "typed": any(k in ("number", "bool", "date") for k in kinds),
                        "summary": None,
                        "summary_by_model": False,
                    }

            if not csv_result:
                continue

            # Add current table rows to cumulative count
            table_row_count = len(csv_result)
            cumulative_row_count += table_row_count

            # Check if cumulative count exceeds threshold
            use_llm_for_rows = cumulative_row_count <= threshold

            if reused:
                # A plain summary states its table's row count: written again for this block's rows.
                table_summary = (
                    decided["summary"] if decided["summary_by_model"]
                    else fallback_table_summary(list(csv_result[0].keys()), table_row_count)
                )
            else:
                plain = fallback_table_summary(list(csv_result[0].keys()), table_row_count)
                table_summary = await self.get_table_summary(llm, csv_result) if by_model else plain
                decided["summary"] = table_summary
                # The model's own summary is reused as written; the plain one (also its answer on a failure) is not.
                decided["summary_by_model"] = table_summary != plain
            # A table cut by the row cap (``cap_tables``, Private modes only) says so first.
            rows_total = int(table.get("rows_total") or 0)
            if rows_total > len(csv_result):
                table_summary = f"{row_cap_lead(len(csv_result), rows_total)} {table_summary}"

            # Create table BlockGroup
            table_group_index = len(block_groups)
            table_row_block_indices = []

            column_headers = list(csv_result[0].keys())

            if use_llm_for_rows:
                # Use LLM for row descriptions; on an update a row the stored version had keeps its text and is not sent.
                digests, row_texts = await stored_row_texts(csv_result)
                pending = [i for i, text in enumerate(row_texts) if text is None]
                row_batch_size = table_row_batch_size()
                batches = [pending[i : i + row_batch_size] for i in range(0, len(pending), row_batch_size)]
                table_retry_budget = RetryBudget.for_batches(len(batches))

                max_concurrent_batches = max(1, min(MAX_CONCURRENT_BATCHES, len(batches)))

                for i in range(0, len(batches), max_concurrent_batches):
                    current_batches = batches[i:i + max_concurrent_batches]
                    # A stop (or any failure) in one batch cancels and awaits the others: no call completes after it.
                    task_results = await gather_or_cancel(*[
                        self.get_rows_text(llm, [csv_result[j] for j in batch], table_summary, retry_budget=table_retry_budget)
                        for batch in current_batches
                    ])
                    for batch, texts in zip(current_batches, task_results):
                        for j, text in zip(batch, texts):
                            row_texts[j] = text
                if len(pending) < len(csv_result):
                    logger.debug(
                        "Table rows: %d kept from the stored version, %d described", len(csv_result) - len(pending), len(pending)
                    )
                # A row whose text is plain fallback gets no digest: the next update describes it again.
                described = [
                    digest if text is not None and not isinstance(text, PlainRowText) else None
                    for digest, text in zip(digests, row_texts)
                ]

                # Create blocks for this table
                for idx, row_text in enumerate(row_texts):
                    if row_text is None:
                        continue
                    block_index = len(blocks)
                    actual_row_number = line_numbers[idx] if idx < len(line_numbers) else idx + 1

                    blocks.append(
                        Block(
                            index=block_index,
                            type=BlockType.TABLE_ROW,
                            format=DataFormat.JSON,
                            data=with_row_digest(
                                {"row_natural_language_text": row_text, "row_number": actual_row_number}, described, idx
                            ),
                            parent_index=table_group_index,
                        )
                    )
                    table_row_block_indices.append(block_index)
            else:
                # Use simple format for rows (skip LLM): configuration, counted apart from degraded rows
                note_rows_over_budget(len(csv_result))
                row_blocks = await _off_loop_if_many_rows(
                    len(csv_result), _simple_row_blocks,
                    csv_result, line_numbers, len(blocks), table_group_index,
                )
                blocks.extend(row_blocks)
                table_row_block_indices.extend(block.index for block in row_blocks)

            num_of_rows = table_row_count
            num_of_cols = len(column_headers)
            num_of_cells = num_of_rows * num_of_cols

            table_group = BlockGroup(
                index=table_group_index,
                type=GroupType.TABLE,
                format=DataFormat.JSON,

                table_metadata=TableMetadata(
                    num_of_rows=num_of_rows,
                    num_of_cols=num_of_cols,
                    num_of_cells=num_of_cells,
                ),
                data={
                    "table_summary": table_summary,
                    "column_headers": column_headers,
                    **({ROW_CAP_KEY: row_cap_entry(table_idx, len(csv_result), rows_total)}
                       if rows_total > len(csv_result) else {}),
                },
                children=BlockGroupChildren.from_indices(block_indices=table_row_block_indices),
            )
            block_groups.append(table_group)

        return BlocksContainer(blocks=blocks, block_groups=block_groups)


