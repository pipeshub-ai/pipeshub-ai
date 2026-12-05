import base64
import json
from collections.abc import Sequence
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from app.utils.aimodels import INDEXING_SDK_RETRIES
from app.utils.jinja_templates import compiled_template
from app.utils.llm import get_llm_for_role
from app.utils.streaming import invoke_with_structured_output_and_reflection

# Maximum number of table rows to include in summary prompts
MAX_TABLE_ROWS_FOR_SUMMARY = 20


class TableSummary(BaseModel):
    summary: str = Field(description="Summary of the table")
    headers: list[str] = Field(description="Column headers of the table")


table_summary_prompt_template = """
# Task:
Provide a clear summary of this table's purpose and content. Also provide the column headers of the table.

# Table Data:
{{table_data}}

# Output Format:
You must return a single valid JSON object with the following structure:
{
    "summary": "Summary of the table",
    "headers": ["Column headers of the table. If no headers are found, return an empty array."]
}

Return the JSON object only, no additional text or explanation.
"""


async def get_table_summary_n_headers(config, table_data) -> Optional[TableSummary]:
    """
    Use LLM to generate a concise summary from table data (grid or structured data).

    Args:
        config: Configuration service
        table_data: Can be:
            - list[list[str]]: Grid representation of table (list of rows, each row is list of cell values)
            - list[dict]: List of dictionaries with column headers as keys (CSV/Excel format)

    Returns:
        TableSummary Pydantic model with summary and headers, or None if parsing fails.
    """
    try:
        # Get LLM
        llm, _ = await get_llm_for_role(
            config, "indexing", reasoning_effort="low", sdk_retries=INDEXING_SDK_RETRIES,
        )

        # Convert table data to text representation
        if isinstance(table_data, list):
            if len(table_data) > 0:
                if isinstance(table_data[0], list):
                    # Grid format: list of lists
                    # Format as simple text table
                    table_text_lines = []
                    for row in table_data[:MAX_TABLE_ROWS_FOR_SUMMARY]:
                        row_text = " | ".join(str(cell) if cell else "" for cell in row)
                        table_text_lines.append(row_text)
                    table_data_str = "\n".join(table_text_lines)
                    if len(table_data) > MAX_TABLE_ROWS_FOR_SUMMARY:
                        table_data_str += f"\n... ({len(table_data) - MAX_TABLE_ROWS_FOR_SUMMARY} more rows)"
                elif isinstance(table_data[0], dict):
                    # Structured format: list of dicts
                    # Format as column: value pairs
                    headers = list(table_data[0].keys())
                    table_data_str = f"Headers: {', '.join(headers)}\n\n"
                    for i, row in enumerate(table_data[:MAX_TABLE_ROWS_FOR_SUMMARY]):
                        row_str = ", ".join(f"{k}: {v}" for k, v in row.items())
                        table_data_str += f"Row {i+1}: {row_str}\n"
                    if len(table_data) > MAX_TABLE_ROWS_FOR_SUMMARY:
                        table_data_str += f"\n... ({len(table_data) - MAX_TABLE_ROWS_FOR_SUMMARY} more rows)"
                else:
                    table_data_str = str(table_data)
            else:
                table_data_str = "Empty table"
        else:
            table_data_str = str(table_data)

        # Prepare prompt
        template = compiled_template(table_summary_prompt_template)
        rendered_form = template.render(table_data=table_data_str)
        messages = [
            {
                "role": "system",
                "content": "You are a data analysis expert.",
            },
            {"role": "user", "content": rendered_form},
        ]

        # Use centralized utility with reflection
        parsed_response = await invoke_with_structured_output_and_reflection(
            llm, messages, TableSummary
        )

        if parsed_response is not None:
            return parsed_response
        else:
            # Return a default TableSummary if parsing fails
            return TableSummary(summary="", headers=[])
    except Exception as e:
        raise e





def unique_column_keys(headers: Sequence[Any], width: Optional[int] = None, *, fill_empty: bool = True) -> list[str]:
    """One distinct key per column, so a repeated or empty header cannot drop a cell.

    A repeated header gets a positional suffix (``At``, ``At (2)``). An empty header becomes
    ``Column_{i+1}`` when ``fill_empty`` (otherwise it stays ``""``). Columns past the end of
    ``headers`` up to ``width`` are named ``Column_{i+1}``. Headers that are already unique
    come back unchanged, and a result passed in again is returned unchanged.
    """
    n = max(len(headers), width or 0)
    texts = ["" if h is None else str(h) for h in headers]
    # Every literal header is reserved first, so a generated name (``At (2)``, ``Column_3``)
    # never takes the name of a column that really has it.
    reserved = {t for t in texts if t}
    keys: list[str] = []
    used: set[str] = set()
    for i in range(n):
        base = texts[i] if i < len(texts) else ""
        if not base and not fill_empty and i < len(texts):
            keys.append("")
            continue
        literal = bool(base)
        if not base:
            base = f"Column_{i + 1}"
        key, n_dup = base, 1
        while key in used or (key in reserved and not (literal and key == base and n_dup == 1)):
            n_dup += 1
            key = f"{base} ({n_dup})"
        used.add(key)
        keys.append(key)
    return keys


def deduplicate_headers(headers: Sequence[str]) -> list[str]:
    """Header, Header_2, Header_3: a repeated header gets a numeric suffix, so a row keyed by its headers keeps every
    column's value. Unique headers come back unchanged."""
    # One name per column: a suffix that is itself a header ("Name", "Name", "Name_2") takes the next free one,
    # or two columns share a key and the row loses one of them.
    seen: dict[str, int] = {}
    used: set[str] = set()
    deduplicated = []
    for header in headers:
        count = seen.get(header, 0) + 1
        unique_name = header if count == 1 else f"{header}_{count}"
        while unique_name in used:
            count += 1
            unique_name = f"{header}_{count}"
        seen[header] = count
        used.add(unique_name)
        deduplicated.append(unique_name)
    return deduplicated


def generate_simple_row_text(row_data: Dict[str, Any]) -> str:
    """
    Generate simple row text in "column: value" format without using LLM.
    Args:
        row_data: Dictionary with column names as keys and cell values as values
    Returns:
        String in format "Column1: value1, Column2: value2, ..."
    """
    # Pieces are joined once: an f-string per column would copy a large value one extra time.
    parts: list[str] = []
    for key, value in row_data.items():
        # Convert value to string, handle None values
        value_str = str(value) if value is not None else "null"
        if parts:
            parts.append(", ")
        parts.extend((format(key), ": ", value_str))
    return "".join(parts)


def image_bytes_to_base64(image_bytes, extention) -> str:
    mime_type = f"image/{extention}"
    base64_encoded = base64.b64encode(image_bytes).decode('utf-8')
    return f"data:{mime_type};base64,{base64_encoded}"


def format_rows_with_index(rows: list[dict]) -> str:
    """Format rows with explicit numbering for clarity."""
    numbered_rows = []
    for i, row in enumerate(rows, 1):
        numbered_rows.append(f"Row {i}: {json.dumps(row, indent=2, ensure_ascii=False)}")
    return "\n".join(numbered_rows)




