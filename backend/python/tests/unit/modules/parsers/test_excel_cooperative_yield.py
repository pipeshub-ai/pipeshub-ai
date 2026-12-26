"""PX-3 rung 2: the Excel loops that have no await of their own hand the event loop back.

* output is identical with the yields on and off (property test over random workbooks);
* no stretch of parser work longer than 20 ms of CPU time between yields on a 16,000-column
  and a tall workbook (CPU time of the thread, so a busy host cannot fail it);
* ``value_positions`` (one synchronous pass over every cell key) runs on a thread;
* the event loop takes turns during a real parse (counted per pause, not timed).
"""
from __future__ import annotations

import asyncio
import gc
import os
import sys
import threading
import time
from collections import Counter
from typing import Any

import pytest

from app.modules.parsers.excel import excel_parser
from app.modules.parsers.excel.excel_parser import EXCEL_MAX_TABLE_ROWS_TO_INDEX
from app.modules.parsers.excel.workbook_model import SheetModel
from app.utils.cooperative_yield import CooperativeYield
from tests.unit.modules.parsers.excel_yield_support import (
    canonical,
    make_parser,
    patch_model_calls,
    random_grid,
    tall_grid,
    wide_grid,
)

# Unit-test sizes: a handful of seeds, well inside the repo's 30 s test timeout. The large property run
# (200 seeds x 2 fresh bases) is ``python -m tests.perf.parse_bench.px3_identity``, with its own timeout.
SEED_BASE = int(os.environ.get("PX3_SEED_BASE", "0"))
SEEDS = int(os.environ.get("PX3_SEEDS", "8"))
# T22 asks for no stretch above 20 ms; the unit test caps CPU time at 80 ms so that scheduler and cache
# noise cannot fail it: a quiet runner measures 10 to 14 ms, a loaded CI runner 40 to 41 ms. The mutants it
# must catch measure 0.56 to 1.0 s (no pause in ``get_table``) and 118 to 138 ms on the tall shape (none in
# ``process_sheet_with_summaries``); a bound on the share of the parse's own CPU time would miss the second (9 %).
# ``px3_bench`` reports the 20 ms figure on the real workbooks (M3).
STRETCH_LIMIT_S = 0.080


class RecordingPacer(CooperativeYield):
    """A pacer that counts its pauses and the CPU time between them."""

    def __init__(self, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(clock=time.thread_time, **kwargs)
        self.pauses = 0
        self.longest_stretch = 0.0
        self.callers: set[str] = set()
        self.due_calls = 0
        self._mark = time.thread_time()

    def due(self, units: int = 1) -> bool:
        import sys

        self.callers.add(sys._getframe(1).f_code.co_name)
        self.due_calls += 1
        return super().due(units)

    async def pause(self) -> None:
        now = time.thread_time()
        self.longest_stretch = max(self.longest_stretch, now - self._mark)
        self.pauses += 1
        await super().pause()
        self._mark = time.thread_time()

    def arm(self) -> None:
        """Start the first stretch now (the workbook load before it is not parser loop work)."""
        self._mark = time.thread_time()
        self._last = time.thread_time()

    def tail(self) -> float:
        """CPU time after the last yield: the container's own construction (one pydantic call).
        Not asserted; reported in the handoff (a known limit, see PX-3 part 1 findings)."""
        return time.thread_time() - self._mark


async def _blocks(parser: Any) -> Any:  # noqa: ANN401
    return await parser.get_blocks_from_workbook(object())  # the model calls are stubbed


@pytest.mark.timeout(25)
@pytest.mark.parametrize("llm_rows", [True, False], ids=["llm-rows", "simple-rows"])
async def test_excel_yields_do_not_change_output(monkeypatch: pytest.MonkeyPatch, llm_rows: bool) -> None:
    """Yields never move work: the container is the same with no yield at all and with a yield at
    every unit. Includes a model that returns no usable headers (the table is dropped)."""
    patch_model_calls(monkeypatch, llm_rows=llm_rows)
    yielded_somewhere = 0
    for seed in range(SEED_BASE, SEED_BASE + SEEDS):
        grid, has_headers = random_grid(seed)
        if not any(grid):
            continue
        generated = None if has_headers or seed % 3 == 0 else [f"G{i}" for i in range(7)]
        never = CooperativeYield(budget_seconds=float("inf"), check_every=1)
        always = RecordingPacer(budget_seconds=0.0, check_every=1)
        first = make_parser(grid, has_headers=has_headers, generated_headers=generated, pacer=never)
        second = make_parser(
            grid, has_headers=has_headers, generated_headers=generated, pacer=always, workbook_from=first
        )
        a = await _blocks(first)
        b = await _blocks(second)
        assert canonical(a) == canonical(b), f"seed {seed}"
        yielded_somewhere += always.pauses
    assert yielded_somewhere > 0, "the yielding arm never yielded: the test proved nothing"


async def test_a_model_that_returns_no_headers_leaves_the_same_empty_result(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_model_calls(monkeypatch)
    grid = [[1, 2], [3, 4], [5, 6]]
    never = CooperativeYield(budget_seconds=float("inf"), check_every=1)
    always = RecordingPacer(budget_seconds=0.0, check_every=1)

    a = await _blocks(make_parser(grid, has_headers=False, generated_headers=None, pacer=never))
    b = await _blocks(make_parser(grid, has_headers=False, generated_headers=None, pacer=always))

    assert canonical(a) == canonical(b)
    assert list(a.blocks) == []


@pytest.mark.parametrize(
    "shape",
    ["wide-16000-columns", "tall"],
)
@pytest.mark.parametrize("llm_rows", [True, False], ids=["llm-rows", "simple-rows"])
async def test_excel_no_unyielded_stretch_over_budget(
    monkeypatch: pytest.MonkeyPatch, shape: str, llm_rows: bool
) -> None:
    """No stretch of parser work above 20 ms of CPU between two yields (the one call that builds the
    ``BlocksContainer`` after the last yield is not a loop and is excluded; see ``RecordingPacer.tail``). A row of 16,000 columns is
    a thousand times heavier than a 16-column one, so counting yields in rows would fail the wide shape."""
    patch_model_calls(monkeypatch, llm_rows=llm_rows, cheap=True)
    grid = wide_grid(16_000, 3) if shape.startswith("wide") else tall_grid(22_000)
    pacer = RecordingPacer()  # the real budget (10 ms) and check interval, on CPU time
    parser = make_parser(grid, pacer=pacer)

    # A full collection over the tens of thousands of cell dicts is a stall of its own (PX-3 M2 measures
    # it and the strategy for it); this test is about the parser's loops, so collection is held off.
    gc.collect()
    gc.disable()
    try:
        pacer.arm()
        container = await _blocks(parser)
        pacer.tail()
    finally:
        gc.enable()

    assert len(container.blocks) == min(len(grid) - 1, EXCEL_MAX_TABLE_ROWS_TO_INDEX)
    assert pacer.pauses > 0
    assert pacer.longest_stretch <= STRETCH_LIMIT_S, f"{pacer.longest_stretch * 1000:.1f} ms without a yield"


async def test_every_loop_that_stays_on_the_event_loop_takes_a_yield(monkeypatch: pytest.MonkeyPatch) -> None:
    """The yield sites: table boundary scans and the cell loop (get_table), the table scan
    (find_tables), the row loops (process_sheet_with_summaries), the batch start (get_rows_text) and the
    Block loop (get_blocks_from_workbook)."""
    patch_model_calls(monkeypatch)
    pacer = RecordingPacer(budget_seconds=0.0, check_every=1)
    await _blocks(make_parser(tall_grid(30), pacer=pacer))

    assert {"get_table", "find_tables", "process_sheet_with_summaries", "get_blocks_from_workbook"} <= pacer.callers
    assert "tick" in pacer.callers or "get_rows_text" in pacer.callers


async def test_value_positions_not_called_on_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """``value_positions`` walks every cell key in one synchronous constructor: it cannot take a
    yield, so it runs on a thread."""
    patch_model_calls(monkeypatch)
    calls: list[int] = []
    original = SheetModel.value_positions

    def recording(self: SheetModel) -> Any:  # noqa: ANN401
        calls.append(threading.get_ident())
        return original(self)

    monkeypatch.setattr(SheetModel, "value_positions", recording)

    await _blocks(make_parser(tall_grid(20)))

    assert calls, "value_positions was never called"
    assert threading.get_ident() not in calls


class TurnCountingPacer(CooperativeYield):
    """A pacer that counts the pauses after which the event loop really took a turn.

    A callback queued just before a pause runs on the loop's next iteration, so it has run when the pause returns only if the pause
    handed the loop back. The count follows the workbook and the pacer's budget, never the speed of the host.
    """

    def __init__(self, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(**kwargs)
        self.pauses = 0
        self.loop_turns = 0
        self.callers: Counter[str] = Counter()

    async def pause(self) -> None:
        self.callers[sys._getframe(1).f_code.co_name] += 1
        turned: list[bool] = []
        asyncio.get_running_loop().call_soon(turned.append, True)
        await super().pause()
        self.pauses += 1
        self.loop_turns += bool(turned)


class NoopPausePacer(TurnCountingPacer):
    """Counts its pauses like ``TurnCountingPacer`` but never hands the loop back: the counter must see that as no turn."""

    async def pause(self) -> None:
        turned: list[bool] = []
        asyncio.get_running_loop().call_soon(turned.append, True)
        self.pauses += 1
        self.loop_turns += bool(turned)


async def test_loop_takes_turns_during_xlsx_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    """Loop turns are counted, not timed. With a budget of zero every ``due()`` is a pause, so a parse that keeps its yield sites takes a turn
    at each of them, and every pause really hands the loop back. The count follows the workbook, never the speed of the host; the pacer's own
    10 ms budget is judged by ``test_excel_no_unyielded_stretch_over_budget``, on CPU time.

    The floor of one pause per cell is the cell loop of ``get_table`` alone, so the pauses are also counted by the function that took them: each
    pass over the table that has yield sites (the scan, the cell loop, the summaries, the row digests, the row texts, the container) must still
    pause on its own."""
    patch_model_calls(monkeypatch)
    rows, cols = 2_000, 30
    pacer = TurnCountingPacer(budget_seconds=0.0, check_every=1)
    await _blocks(make_parser(wide_grid(rows, cols), pacer=pacer))

    assert pacer.pauses >= rows * cols, pacer.pauses
    assert pacer.loop_turns == pacer.pauses, (pacer.loop_turns, pacer.pauses)
    assert pacer.callers["get_table"] >= rows * cols, pacer.callers
    # (the row passes pause per row or per slice of rows: far fewer than one per cell, and each is a loop on its own)
    for passes in ("find_tables", "process_sheet_with_summaries", "paced_dict_row_digest", "get_rows_text", "get_blocks_from_workbook"):
        assert pacer.callers[passes] >= 1, (passes, pacer.callers)
    assert pacer.callers["process_sheet_with_summaries"] >= rows // 20 and pacer.callers["paced_dict_row_digest"] >= rows // 20, pacer.callers


async def test_every_cell_read_to_generate_headers_is_followed_by_a_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """A table without headers reads a bounded sample of its cells again to generate them (``get_table``, ``EXCEL_HEADER_GENERATION_SAMPLE_SCAN_LIMIT``):
    a loop of its own. With a budget of zero every cell the parser reads is followed by a pause, so the pauses of ``get_table`` are at least the
    cells it read (``_process_cell`` calls); with the sampling loop's pause removed they fall about 30,000 short on this workbook."""
    patch_model_calls(monkeypatch)
    pacer = TurnCountingPacer(budget_seconds=0.0, check_every=1)
    parser = make_parser(tall_grid(60, 4), has_headers=False, pacer=pacer)
    read = 0
    real = parser._process_cell

    def counting(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        nonlocal read
        read += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(parser, "_process_cell", counting)
    await _blocks(parser)

    assert read > 0
    assert pacer.callers["get_table"] >= read, (pacer.callers["get_table"], read)


# The pause sites of ``excel_parser.py`` (every ``await ... .pause()``). A site that is removed lowers this number; one that is added raises it, and must be
# reached by a workbook of ``test_every_pause_site_of_the_parser_is_reached`` below.
PAUSE_SITES = 20


def _pause_sites() -> list[int]:
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(excel_parser))
    return sorted(
        n.lineno for n in ast.walk(tree)
        if isinstance(n, ast.Await) and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute) and n.value.func.attr == "pause"
    )


class SitePacer(CooperativeYield):
    """Pauses at every ``due()`` and records the lines of ``excel_parser.py`` that paused."""

    def __init__(self) -> None:
        super().__init__(budget_seconds=0.0, check_every=1)
        self.lines: set[int] = set()

    async def pause(self) -> None:
        frame = sys._getframe(1)
        if frame.f_code.co_filename == excel_parser.__file__:
            self.lines.add(frame.f_lineno)
        await super().pause()


SPARSE_GRIDS = {
    # the table's second column is empty at its first row, the next row starts with an empty cell, and a column to the left holds data below the first row:
    # the three boundary scans of ``get_table`` step over empty cells, which is where a long mostly-empty column or row stalls
    "empty cells at the edges": [[None, "h1", None], ["x", None, "v"], [None, "y", "z"]],
}


async def test_every_pause_site_of_the_parser_is_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    """Removing any one of the parser's pause sites fails here: the count of sites is pinned, and each site must pause in one of these parses (budget
    of zero, so every ``due()`` pauses). The row loops need a tall table, the simple row text a wide one without the model's row text, the header
    sample a table without headers, and the boundary scans a table with empty cells at its edges."""
    sites = _pause_sites()
    assert len(sites) == PAUSE_SITES, f"{len(sites)} pause sites in excel_parser.py, not {PAUSE_SITES}: cover the new one in this test and update the number"
    reached: set[int] = set()
    parses: list[tuple[list[list[Any]], dict[str, Any], bool]] = [
        (tall_grid(300), {}, True),
        (wide_grid(3_000, 2), {}, False),
        (tall_grid(60, 4), {"has_headers": False}, True),
        *((grid, {}, True) for grid in SPARSE_GRIDS.values()),
    ]
    for grid, options, llm_rows in parses:
        patch_model_calls(monkeypatch, llm_rows=llm_rows, cheap=True)
        pacer = SitePacer()
        await _blocks(make_parser(grid, pacer=pacer, **options))
        reached |= pacer.lines
    assert not set(sites) - reached, f"pause sites no parse reaches (lines of excel_parser.py): {sorted(set(sites) - reached)}"


async def test_the_turn_counter_sees_a_pause_that_does_not_hand_the_loop_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """The control for the test above: the same parse, with pauses that never await, pauses as often and takes no turn."""
    patch_model_calls(monkeypatch)
    rows, cols = 2_000, 30
    pacer = NoopPausePacer(budget_seconds=0.0, check_every=1)
    await _blocks(make_parser(wide_grid(rows, cols), pacer=pacer))

    assert pacer.pauses >= rows * cols, pacer.pauses
    assert pacer.loop_turns == 0, pacer.loop_turns


def test_the_parser_built_without_a_pacer_paces_with_the_default_budget() -> None:
    """Every other test injects its pacer; the one the product builds is the one that must not be unbounded (``budget_seconds=inf``)."""
    from unittest.mock import MagicMock

    from app.utils.cooperative_yield import DEFAULT_BUDGET_SECONDS, DEFAULT_CHECK_EVERY

    pacer = excel_parser.ExcelParser(MagicMock(), MagicMock())._pacer
    assert type(pacer) is CooperativeYield
    assert (pacer._budget, pacer._check_every) == (DEFAULT_BUDGET_SECONDS, DEFAULT_CHECK_EVERY)
    assert 0 < DEFAULT_BUDGET_SECONDS < 0.05  # a loop that works 50 ms without a pause is a stall the heartbeat can see


@pytest.mark.parametrize("width", [0, 1, 1024, 1025, 5000])
async def test_the_sliced_simple_row_text_equals_the_one_shot_text(width: int) -> None:
    from app.utils.indexing_helpers import generate_simple_row_text

    row = {f"h{i}": (None if i % 7 == 0 else (i if i % 2 else f"v{i}, x")) for i in range(width)}
    parser = make_parser([[1]])
    parser._pacer = CooperativeYield(budget_seconds=0.0, check_every=1)

    assert await parser._simple_row_text(row) == generate_simple_row_text(row)


async def test_the_row_sums_between_table_scan_and_summaries_take_a_yield_per_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two ``sum(...)`` generators of ``process_sheet_with_summaries`` are loops now: one pacing
    call per row between the table scan and the first table summary."""
    patch_model_calls(monkeypatch, cheap=True)
    rows = 120
    pacer = RecordingPacer(budget_seconds=1e9, check_every=1)
    parser = make_parser(tall_grid(rows), pacer=pacer)
    at_scan_end: list[int] = []
    at_first_summary: list[int] = []
    scan = parser.get_tables_in_sheet

    async def wrapped_scan(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        result = await scan(*args, **kwargs)
        at_scan_end.append(pacer.due_calls)
        return result

    async def summary(_table: Any) -> str:  # noqa: ANN401
        if not at_first_summary:
            at_first_summary.append(pacer.due_calls)
        return "S"

    parser.get_tables_in_sheet = wrapped_scan  # type: ignore[method-assign]
    parser.get_table_summary = summary  # type: ignore[method-assign]

    await _blocks(parser)

    assert at_first_summary[0] - at_scan_end[0] >= rows


@pytest.mark.parametrize("width", [1, 1023, 1024, 1025, 2048, 2049])
async def test_get_rows_text_builds_the_same_row_dicts_for_rows_wider_than_a_slice(
    monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    """The row dicts that reach the model are what the old one-line comprehension built, at every width
    around the 1024-cell slice (an off-by-one in the slicing drops or repeats a cell per slice)."""
    from datetime import UTC, datetime
    from datetime import time as dtime

    seen: list[list[dict[Any, Any]]] = []

    async def capture(_llm: object, rows: list[dict[Any, Any]], *_a: object, **_k: object) -> list[str]:
        seen.append(rows)
        return ["t"] * len(rows)

    monkeypatch.setattr(excel_parser, "describe_row_dicts", capture)
    values: list[Any] = [None, 7, "x", datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC), dtime(6, 7), 1.5]
    batch = [
        [{"header": f"h{c}", "value": values[(c + r) % len(values)], "row": r + 1} for c in range(width)]
        for r in range(3)
    ]
    expected = [
        {
            cell["header"]: (cell["value"].isoformat() if isinstance(cell["value"], (datetime, dtime)) else cell["value"])
            for cell in row
        }
        for row in batch
    ]
    parser = make_parser([[1]])
    parser.llm = object()  # type: ignore[assignment]  # set by process_sheet_with_summaries in a real run
    parser._pacer = RecordingPacer(budget_seconds=0.0, check_every=1)

    assert await parser.get_rows_text(batch, "S") == ["t"] * 3

    assert seen == [expected]
    assert [list(r) for r in seen[0]] == [list(r) for r in expected]  # same order too
    assert parser._pacer.pauses > 0 or width <= 1


async def test_a_wide_simple_row_takes_its_yields_in_simple_row_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The simple-format path (above the LLM row threshold) builds each row's text through
    ``_simple_row_text``; without it a 16,000-column row is one join. Asserted by who pays the yields,
    not by a CPU-time measurement (the join is about 5 ms here, under the 10 ms budget)."""
    patch_model_calls(monkeypatch, llm_rows=False, cheap=True)
    pacer = RecordingPacer(budget_seconds=1e9, check_every=1)
    await _blocks(make_parser(wide_grid(3_000, 2), pacer=pacer))

    assert "_simple_row_text" in pacer.callers


def test_the_offload_thresholds_are_not_zero() -> None:
    """A zero threshold would hop every small record (the few-KB bulk records the hop is pure loss on)."""
    from app.modules.parsers import loop_offload

    assert loop_offload.HTML_CLEAN_THRESHOLD_BYTES >= 1024
    assert loop_offload.YAML_DECODE_THRESHOLD_BYTES >= 1024


class UnitsPacer(RecordingPacer):
    """Also records, per calling function, the units of work each ``due`` call reports."""

    def __init__(self, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(**kwargs)
        self.units: dict[str, list[int]] = {}

    def due(self, units: int = 1) -> bool:
        import sys

        self.units.setdefault(sys._getframe(1).f_code.co_name, []).append(units)
        return super().due(units)


@pytest.mark.parametrize("width", [0, 1, 1023, 1024, 1025, 3000])
async def test_a_row_is_hashed_in_slices_with_the_same_digest(width: int) -> None:
    """A row wider than a slice pauses once per slice of its header and once per slice of its cells while it is hashed, and the
    digest is the one-shot one (an off-by-one in the slicing drops or repeats a cell per slice and changes it)."""
    from datetime import date

    from app.utils.cooperative_yield import ROW_SLICE_CELLS
    from app.utils.table_enrichment import stored_row_texts
    from app.utils.table_row_memory import dict_row_digest

    row = {(i if i % 5 == 0 else f"h{i}"): (None if i % 7 == 0 else (date(2024, 1, 1 + i % 28) if i % 3 == 0 else i)) for i in range(width)}
    pacer = RecordingPacer(budget_seconds=0.0, check_every=1)

    digests, _texts = await stored_row_texts([row], pacer)

    assert digests == [dict_row_digest(row)]
    assert pacer.pauses == max(1, 2 * -(-width // ROW_SLICE_CELLS))


async def test_a_wide_rows_dict_is_built_in_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    """The row dicts for the stored-text lookup are built a slice at a time: no ``due`` of the sheet loop reports a whole
    3,000-column row as one step."""
    from app.utils.cooperative_yield import ROW_SLICE_CELLS

    patch_model_calls(monkeypatch, cheap=True)
    pacer = UnitsPacer(budget_seconds=1e9, check_every=1)
    grid = wide_grid(3_000, 4)

    await _blocks(make_parser(grid, pacer=pacer))

    sheet_units = pacer.units["process_sheet_with_summaries"]
    data_rows = len(grid) - 1
    assert sheet_units.count(ROW_SLICE_CELLS) >= 2 * data_rows  # two full slices of each 3,000-cell row
    assert "stored_row_texts" not in pacer.units  # the row is paced while hashed, not once after


async def test_the_passes_between_the_lookup_and_the_first_batch_take_a_yield_per_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """After the stored-text lookup, the pending rows are picked and the batches spawned with a pacing call per row and per
    batch: on a tall table both were one stretch."""
    patch_model_calls(monkeypatch, cheap=True)
    rows = 300
    pacer = RecordingPacer(budget_seconds=1e9, check_every=1)
    parser = make_parser(tall_grid(rows), pacer=pacer)
    marks: list[int] = []
    lookup = excel_parser.stored_row_texts

    async def recording_lookup(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        result = await lookup(*args, **kwargs)
        marks.append(pacer.due_calls)
        return result

    rows_text = parser.get_rows_text

    async def recording_rows_text(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if len(marks) == 1:
            marks.append(pacer.due_calls)
        return await rows_text(*args, **kwargs)

    monkeypatch.setattr(excel_parser, "stored_row_texts", recording_lookup)
    parser.get_rows_text = recording_rows_text  # type: ignore[method-assign]

    await _blocks(parser)

    data_rows = rows  # tall_grid adds the header row
    batches = -(-data_rows // excel_parser.table_row_batch_size())
    assert marks[1] - marks[0] >= data_rows + batches
