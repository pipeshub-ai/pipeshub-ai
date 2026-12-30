"""The ceilings, and the margin between them and what the corpus spends.

The table ceilings are two record-level counters core fills itself: ``table_calls`` and ``table_rows``. **The margin is 2**:
each default is at least twice what the worst record the code allows spends, and **a ceiling hit on the corpus fails the
test**. The corpus is built from the constants the parsers and the library use (the most tables a file asks the model about,
the most calls a table spends, the row budget and the library's measured row multiplier), run through the same
``SpendCeilings`` the endpoint uses.
"""

from __future__ import annotations

import pytest

from app.modules.parsers.csv.csv_parser import MAX_TABLES_FOR_LLM
from app.modules.parsers.excel.excel_parser import MAX_HEADER_COUNT_RETRIES
from app.services.paid_calls.ceilings import (
    OCR_CALLS_PER_PAGE,
    TABLE_CEILING_MARGIN,
    MemoryCounters,
    SpendCeilings,
    table_calls_ceiling,
    table_rows_ceiling,
)
from app.services.paid_calls.interface import PaidCeilingExceeded, TablePurpose
from app.utils.concurrency import max_table_rows_for_llm

#: Measured over 2,160 tables and 3 seeds: the library carries at most this multiple of a table's rows under any model behaviour.
ROW_MULTIPLIER = 2.63
#: The most calls one table spends: Excel is 1 detection + (1 + MAX_HEADER_COUNT_RETRIES) generations + 1 summary.
EXCEL_CALLS_PER_TABLE = 1 + (1 + MAX_HEADER_COUNT_RETRIES) + 1


def test_the_margin_is_two() -> None:
    assert TABLE_CEILING_MARGIN == 2
    assert OCR_CALLS_PER_PAGE == 8


def test_there_are_nine_table_purposes() -> None:
    assert len(TablePurpose) == 9
    assert {p.value for p in TablePurpose} >= {"table_first", "table_summary_headers", "table_rows"}
    assert not {p.value for p in TablePurpose} & {"pdf_table_structure", "pdf_table_summary"}


def corpus_spend() -> tuple[int, int]:
    """``(table_calls, table_rows)`` of the worst record: every table of an Excel workbook at the most calls, and its row budget."""
    calls = MAX_TABLES_FOR_LLM * EXCEL_CALLS_PER_TABLE
    rows = int(ROW_MULTIPLIER * max_table_rows_for_llm())
    return calls, rows


def test_the_row_ceiling_default_is_exactly_six_times_the_row_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate: p5 measured 2.63 x; margin 2 needs at least 5.26 x; the default is 6 x (a plain 3 x + 500 is too low).
    Pinned exactly, so a lowering to 5.3 x (which would still pass the margin test) is a decision, not a drift."""
    monkeypatch.delenv("PAID_CALLS_TABLE_ROWS_PER_RECORD", raising=False)
    assert table_rows_ceiling() == 6 * max_table_rows_for_llm()
    assert 6 >= TABLE_CEILING_MARGIN * ROW_MULTIPLIER


def test_each_default_is_at_least_twice_what_the_corpus_spends() -> None:
    calls, rows = corpus_spend()
    assert table_calls_ceiling() >= TABLE_CEILING_MARGIN * calls
    assert table_rows_ceiling() >= TABLE_CEILING_MARGIN * rows


async def test_no_ceiling_is_hit_on_the_corpus() -> None:
    calls, rows = corpus_spend()
    spend = SpendCeilings(MemoryCounters(), max_pages=lambda: 500)
    try:
        for _ in range(calls):
            await spend.charge_table("jti-corpus", TablePurpose.EXCEL_SUMMARY)
        carried = 0
        while carried < rows:
            batch = min(50, rows - carried)
            await spend.charge_table("jti-corpus", TablePurpose.TABLE_ROWS, rows=batch)
            carried += batch
    except PaidCeilingExceeded as exc:        # a ceiling hit on the corpus is a failure, not a pass
        pytest.fail(f"the corpus reached a ceiling: {exc}")


async def test_one_call_past_each_ceiling_is_refused_and_each_counter_is_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CALLS_TABLE_CALLS_PER_RECORD", "5")
    monkeypatch.setenv("PAID_CALLS_TABLE_ROWS_PER_RECORD", "40")
    spend = SpendCeilings(MemoryCounters(), max_pages=lambda: 500)
    for _ in range(5):
        await spend.charge_table("j", TablePurpose.CSV_SUMMARY)
    with pytest.raises(PaidCeilingExceeded) as calls:
        await spend.charge_table("j", TablePurpose.TABLE_FIRST)
    assert calls.value.scope == "table_calls"
    await spend.charge_table("j", TablePurpose.TABLE_ROWS, rows=40)        # the row counter is separate
    with pytest.raises(PaidCeilingExceeded) as rows:
        await spend.charge_table("j", TablePurpose.TABLE_ROWS, rows=1)
    assert rows.value.scope == "table_rows"
    await spend.charge_table("other-grant", TablePurpose.CSV_SUMMARY)       # per grant: another record is not blocked


def test_no_caller_label_or_issuer_hint_is_read() -> None:
    import inspect

    assert list(inspect.signature(SpendCeilings.charge_ocr_page).parameters) == ["self", "jti", "page_number"]
    assert list(inspect.signature(SpendCeilings.charge_table).parameters) == ["self", "jti", "purpose", "rows"]
