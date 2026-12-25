"""Round 4 of the worker-load design (MEM-6b): prompts, per-table overhead, LLM text, sparse scan."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.modules.parsers.excel import excel_parser as module
from app.modules.parsers.excel import workbook_model
from app.services.parsing.interface import ParseError
from app.utils import user_errors
from app.utils.indexing_helpers import generate_simple_row_text
from tests.support.excel_workbooks import MAIN_NS, load, workbook_zip
from tests.support.table_model import count_hashed_bytes, keyed_answer


def _quiet(parser) -> None:
    quiet = logging.getLogger("round4.quiet")
    quiet.setLevel(logging.CRITICAL + 1)
    quiet.propagate = False
    parser.logger = quiet


def _big_cell_workbook(chars: int) -> bytes:
    sst = f'<?xml version="1.0"?><sst xmlns="{MAIN_NS}"><si><t>{"x" * chars}</t></si></sst>'
    rows = (
        '<row r="1"><c r="A1" t="inlineStr"><is><t>a</t></is></c><c r="B1" t="inlineStr"><is><t>b</t></is></c></row>'
        '<row r="2"><c r="A2" t="s"><v>0</v></c><c r="B2"><v>2</v></c></row>'
        + "".join(f'<row r="{r}"><c r="A{r}"><v>{r}</v></c><c r="B{r}"><v>{r}</v></c></row>' for r in range(3, 6))
    )
    return workbook_zip(f"<sheetData>{rows}</sheetData>", extra={"xl/sharedStrings.xml": sst})


def _keyed_for(messages: list) -> SimpleNamespace:
    """A well-formed keyed answer for the rows in the prompt."""
    return keyed_answer(messages, lambda _i, _row: "d")


def test_prompts_carry_a_bounded_slice_of_a_huge_cell(monkeypatch) -> None:
    parser = load(_big_cell_workbook(2_000_000))
    _quiet(parser)
    seen: list[int] = []

    async def structured(_llm: object, messages: list, _schema: object, *a: object, **k: object) -> SimpleNamespace:
        seen.append(sum(len(str(m.content)) for m in messages))
        return SimpleNamespace(has_headers=True, num_header_rows=1, confidence="high", reasoning="r")

    async def call_llm(messages: list, *a: object, **k: object) -> SimpleNamespace:
        seen.append(sum(len(str(m.content)) for m in messages))
        return SimpleNamespace(content="summary")

    async def rows(_llm: object, messages: list, *_a: object, **_k: object) -> SimpleNamespace:
        seen.append(sum(len(str(m.content)) for m in messages))
        return _keyed_for(messages)

    monkeypatch.setattr("app.utils.streaming.invoke_with_structured_output_and_reflection", structured)
    monkeypatch.setattr("app.utils.table_enrichment.invoke_with_structured_output_and_reflection", rows)
    monkeypatch.setattr("app.services.paid_calls.table_sites.call_summary_model", lambda _llm, messages: call_llm(messages))
    asyncio.run(parser.get_blocks_from_workbook(MagicMock()))
    assert len(seen) >= 3  # header detection, summary and row text were all built
    assert max(seen) < 200_000, seen


def test_the_fallback_row_text_keeps_the_whole_cell(monkeypatch) -> None:
    # the prompt is cut, the output is not: when the LLM gives nothing the row text is the full row
    parser = load(_big_cell_workbook(100_000))
    _quiet(parser)
    parser.llm = MagicMock()

    async def none(*a: object, **k: object) -> None:
        return None

    monkeypatch.setattr("app.utils.table_enrichment.invoke_with_structured_output_and_reflection", none)
    row = [{"header": "a", "value": "y" * 100_000}, {"header": "b", "value": 1}]
    texts = asyncio.run(parser.get_rows_text([row], "s"))
    assert texts == [generate_simple_row_text({"a": "y" * 100_000, "b": 1})]
    assert len(texts[0]) > 100_000


def test_simple_row_text_format_is_unchanged() -> None:
    assert generate_simple_row_text({}) == ""
    assert generate_simple_row_text({"a": 1}) == "a: 1"
    assert generate_simple_row_text({"a": None, 3: "x", None: 2.5}) == "a: null, 3: x, None: 2.5"


def test_llm_row_texts_are_charged_as_each_batch_arrives(monkeypatch) -> None:
    rows = "".join(
        f'<row r="{r}"><c r="A{r}"><v>{r}</v></c><c r="B{r}"><v>{r}</v></c></row>' for r in range(1, 1001)
    )
    parser = load(workbook_zip(f"<sheetData>{rows}</sheetData>"))
    _quiet(parser)
    # 1000 rows are 20 batches of 50, 10 at a time. The test, not the event loop, decides which
    # batches finish: batch 0 returns once all ten running batches have started; the rest block
    # until they are cancelled.
    started: list[int] = []
    completed: list[int] = []
    cancelled: list[int] = []
    stopped: list[int] = []
    charged: list[int] = []
    ten_running = asyncio.Event()
    never = asyncio.Event()

    async def detect(_rows: object, _llm: object) -> SimpleNamespace:
        return SimpleNamespace(has_headers=True, num_header_rows=1, confidence="high")

    async def summary(_table: object) -> str:
        return "s"

    async def get_rows_text(batch: list, _summary: str, **_kwargs: object) -> list[str]:
        index = len(started)
        started.append(index)
        if len(started) == 10:
            ten_running.set()
        try:
            await (ten_running.wait() if index == 0 else never.wait())
        except asyncio.CancelledError:
            cancelled.append(index)
            raise
        completed.append(index)
        return ["z" * 100_000] * len(batch)

    real_charge_text = module._OutputBudget.charge_text

    def spy(self: object, *texts: object) -> None:
        charged.append(sum(len(t) for t in texts if isinstance(t, str) and len(t) >= 100_000))
        real_charge_text(self, *texts)

    parser.detect_excel_headers_with_llm = detect
    parser.get_table_summary = summary
    parser.get_rows_text = get_rows_text
    monkeypatch.setattr(module._OutputBudget, "charge_text", spy)
    monkeypatch.setenv("MAX_TABLE_ROWS_FOR_LLM", "5000")
    parser._output.left = 10_000_000  # one batch of 50 x 100 KB x 2 is 10 MB

    async def run() -> None:
        # the timeout only turns "charged after all batches" (a hang here) into a failure
        try:
            await asyncio.wait_for(parser.get_blocks_from_workbook(MagicMock()), timeout=60)
        finally:
            # what was stopped by the time the error left the parser (asyncio.run cancels the rest later)
            stopped.extend(cancelled)

    with pytest.raises(ParseError) as raised:
        asyncio.run(run())
    assert raised.value.message == user_errors.EXCEL_TOO_LARGE
    # the first arrival was charged (as it arrived, while nine batches were still running) and refused
    assert completed == [0]
    assert [c for c in charged if c] == [50 * 100_000]
    # the refusal stopped every batch that was running; none returned and none was charged
    assert sorted(stopped) == [i for i in started if i != 0]
    assert len(started) >= 10


def test_a_stray_far_cell_does_not_probe_the_bounding_box(monkeypatch) -> None:
    rows = (
        '<row r="1"><c r="A1" t="inlineStr"><is><t>a</t></is></c><c r="B1" t="inlineStr"><is><t>b</t></is></c></row>'
        '<row r="2"><c r="A2"><v>1</v></c><c r="B2"><v>2</v></c></row>'
        '<row r="60000"><c r="KN60000"><v>5</v></c></row>'
    )
    parser = load(workbook_zip(f"<sheetData>{rows}</sheetData>"))
    _quiet(parser)
    probes = [0]
    real = workbook_model.SheetModel.raw_value

    def counting(self: object, row: int, col: int) -> object:
        probes[0] += 1
        return real(self, row, col)

    monkeypatch.setattr(workbook_model.SheetModel, "raw_value", counting)

    async def detect(_rows: object, _llm: object) -> SimpleNamespace:
        return SimpleNamespace(has_headers=True, num_header_rows=1, confidence="high")

    async def summary(_table: object) -> str:
        return "s"

    parser.detect_excel_headers_with_llm = detect
    parser.get_table_summary = summary
    monkeypatch.setenv("MAX_TABLE_ROWS_FOR_LLM", "0")
    asyncio.run(parser.get_blocks_from_workbook(MagicMock()))
    # the box is 60 000 x 300 = 18 M positions; only populated rows are scanned
    assert probes[0] < 1_000_000, probes[0]


def _wide_rows(n_rows: int, n_cols: int) -> list[list[dict]]:
    big = "w" * 20_000
    return [[{"header": f"h{c}", "value": big + str(r)} for c in range(n_cols)] for r in range(n_rows)]


def test_a_wide_row_text_prompt_is_refused_before_it_is_built(monkeypatch) -> None:
    # 50 rows x 40 columns x 20 000 chars is 40 MB of prompt text, copied several times
    parser = load(_big_cell_workbook(10))
    _quiet(parser)
    parser.llm = MagicMock()
    parser._output.left = 20_000_000
    built = [0]
    hashed = count_hashed_bytes(monkeypatch)

    async def rows(_llm: object, messages: list, *_a: object, **_k: object) -> SimpleNamespace:
        built[0] += 1
        return _keyed_for(messages)

    import app.utils.table_enrichment as te

    original = te.invoke_with_structured_output_and_reflection
    te.invoke_with_structured_output_and_reflection = rows
    try:
        with pytest.raises(ParseError) as raised:
            asyncio.run(parser.get_rows_text(_wide_rows(50, 40), "s"))
    finally:
        te.invoke_with_structured_output_and_reflection = original
    assert raised.value.message == user_errors.EXCEL_TOO_LARGE
    assert built[0] == 0  # the LLM was never called: the prompt was not built
    assert hashed[0] < 2_000_000, "the row keys must not serialise the 40 MB of cells before the guard refuses them"


def test_a_wide_row_text_prompt_within_budget_is_charged_at_least_what_it_allocates(monkeypatch) -> None:
    import tracemalloc

    parser = load(_big_cell_workbook(10))
    _quiet(parser)
    parser.llm = MagicMock()
    lowest = [parser._output.left]
    start = parser._output.left
    real_charge = module._OutputBudget.charge

    def watch(self: object, nbytes: int) -> None:
        real_charge(self, nbytes)
        lowest[0] = min(lowest[0], self.left)

    async def rows(_llm: object, messages: list, *_a: object, **_k: object) -> SimpleNamespace:
        return _keyed_for(messages)

    monkeypatch.setattr(module._OutputBudget, "charge", watch)
    monkeypatch.setattr("app.utils.table_enrichment.invoke_with_structured_output_and_reflection", rows)
    data = _wide_rows(50, 4)  # 4 MB of values
    tracemalloc.start(1)
    try:
        before, _ = tracemalloc.get_traced_memory()
        asyncio.run(parser.get_rows_text(data, "s"))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    charged = start - lowest[0]
    # the slack covers the fixed cost of the keyed answer (parsed entries, alignment), not data-sized
    assert peak - before <= charged + 250_000, f"allocated {(peak - before) / 1e6:.1f} MB, charged {charged / 1e6:.1f} MB"
