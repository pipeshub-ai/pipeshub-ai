"""A table the provider cannot describe now makes its record wait, as an image does, instead of being stored as plain text.

"Cannot serve now" is a refusal that sent nothing (an open circuit) or a throttle that named a wait. The record waits only
while its retry would not buy again an answer it already paid for.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from openpyxl import Workbook

from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.models.blocks import (
    Block,
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    BlockType,
    DataFormat,
    GroupType,
)
from app.modules.indexing.rate_limit_deferral import (
    provider_rate_limit_wait,
    provider_refusal_wait,
)
from app.modules.parsers.csv.csv_parser import CSVParser
from app.modules.parsers.excel.excel_parser import ExcelParser
from app.services.llm_gateway.gateway import (
    LLMGateway,
    ProviderUnavailableError,
    RateLimited,
)
from app.services.paid_cache.access import set_ambient_cache, start_run
from app.services.paid_cache.cache import PaidResultCache
from app.services.paid_cache.run import clear_run
from app.services.paid_calls.table_sites import RecordMustWait
from app.utils import table_enrichment
from tests.support.paid_cache import MemoryResultStore, record_in_flight
from tests.support.provider_errors import openai_error
from tests.support.table_model import HEAD, FakeTableModel, make_rows
from tests.unit.events.test_empty_file_ends_empty import _graph, _processor

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from app.services.paid_cache.run import RunScope

LOG = logging.getLogger("test-tables-wait")
WAIT_S = 120.0


def throttled() -> RateLimited:
    return RateLimited("p asks for 120s, which this call does not wait for", provider="p", retry_after=WAIT_S)


def refused() -> ProviderUnavailableError:
    return ProviderUnavailableError("circuit open", provider="p", retry_after=WAIT_S, sent=False)


def failed_after_sending() -> ProviderUnavailableError:
    return ProviderUnavailableError("503 from the provider", provider="p", sent=True)


CANNOT_SERVE_NOW = pytest.mark.parametrize("error", [throttled, refused])


class _PassThroughGateway:
    """The model's error reaches the caller as the gateway raised it, with no process-wide breaker shared between tests."""

    async def invoke(self, model: Any, messages: Any, **_kw: Any) -> Any:  # noqa: ANN401
        return await model.ainvoke(messages)


@pytest.fixture(autouse=True)
def _gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_gateway(monkeypatch, _PassThroughGateway())


def _use_gateway(monkeypatch: pytest.MonkeyPatch, gateway: object) -> None:
    monkeypatch.setattr("app.utils.streaming.get_llm_gateway", lambda: gateway)
    monkeypatch.setattr("app.services.llm_gateway.gateway.get_llm_gateway", lambda: gateway)


@pytest.fixture(autouse=True)
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryResultStore]:
    memory = MemoryResultStore()
    cache = PaidResultCache(memory)
    monkeypatch.setattr("app.services.paid_cache.access.paid_cache_for", lambda *_a, **_k: cache)
    set_ambient_cache(cache)
    yield memory
    set_ambient_cache(None)


@contextlib.contextmanager
def _record() -> Iterator[RunScope]:
    """The record in flight and its paid run, as ``EventProcessor`` and the parse route open them."""
    with record_in_flight():
        run = start_run("rev-1", "index")
        assert run is not None
        try:
            yield run
        finally:
            clear_run()


class _Down:
    """A model whose every call fails with ``error()``."""

    model_name = "down"

    def __init__(self, error: Callable[[], Exception]) -> None:
        self.error, self.calls = error, 0

    async def ainvoke(self, _messages: list, **_kw: object) -> object:
        self.calls += 1
        raise self.error()


def _grid(table: int, rows: int = 3) -> list[list[str]]:
    return [HEAD, *[[f"REG{i}", f"0x{table:X}{i:02X}", "0"] for i in range(rows)]]


def _failing_from(call: int, error: Callable[[], Exception], **kw: object) -> FakeTableModel:
    """Answers well until its ``call``-th request, which (like every later one) fails."""
    return FakeTableModel(lambda _k, _ids, n: "nonretryable" if n >= call else "ok", stop=error(), **kw)  # type: ignore[arg-type]


# --- Every way a table is described -------------------------------------------------------------------------------------


async def _docling_tables(llm: object) -> object:
    return await table_enrichment.enrich_tables(llm, [_grid(1), _grid(2)], logger=LOG)


async def _table_rows(llm: object) -> object:
    return await table_enrichment.describe_row_dicts(
        llm, [{"Name": f"REG{i}"} for i in range(3)], "Registers", LOG, budget=table_enrichment.RetryBudget(0),
    )


def _blocks(tables: int) -> BlocksContainer:
    container = BlocksContainer(blocks=[], block_groups=[])
    for t in range(tables):
        rows = []
        for row in _grid(t)[1:]:
            rows.append(len(container.blocks))
            container.blocks.append(Block(index=rows[-1], type=BlockType.TABLE_ROW, format=DataFormat.JSON,
                                          parent_index=t, data={"cells": row}))
        container.block_groups.append(BlockGroup(
            index=t, type=GroupType.TABLE, format=DataFormat.JSON, data={"table_markdown": "| x |"},
            children=BlockGroupChildren.from_indices(block_indices=rows),
        ))
    return container


async def _block_tables(llm: object) -> object:
    return await table_enrichment.enhance_tables_with_llm(_blocks(2), MagicMock(), LOG, llm=llm)  # type: ignore[arg-type]


async def _csv_detect(llm: object) -> object:
    return await CSVParser(MagicMock()).detect_headers_with_llm(_grid(1), llm)  # type: ignore[arg-type]


async def _csv_generate(llm: object) -> object:
    return await CSVParser(MagicMock()).generate_headers_with_llm(_grid(1), 3, llm)  # type: ignore[arg-type]


async def _csv_summary(llm: object) -> object:
    return await CSVParser(MagicMock()).get_table_summary(llm, [{"Name": "a"}])


async def _csv_rows(llm: object) -> object:
    return await CSVParser(MagicMock()).get_rows_text(llm, [{"Name": "a"}], "Registers")


def _excel(llm: object) -> ExcelParser:
    parser = ExcelParser(LOG, MagicMock())
    parser.llm = llm  # type: ignore[assignment]
    return parser


_SHEET_TABLE = {"headers": ["Name"], "data": [[{"header": "Name", "value": "a", "row": 2}]]}


async def _excel_detect(llm: object) -> object:
    return await _excel(llm).detect_excel_headers_with_llm(_grid(1), llm)  # type: ignore[arg-type]


async def _excel_generate(llm: object) -> object:
    return await _excel(llm).generate_excel_headers_with_llm([(1, ["a", "b", "c"], 0)], 3, llm)  # type: ignore[arg-type]


async def _excel_summary(llm: object) -> object:
    return await _excel(llm).get_table_summary(_SHEET_TABLE)


async def _excel_rows(llm: object) -> object:
    return await _excel(llm).get_rows_text(_SHEET_TABLE["data"], "Registers")


PATHS = pytest.mark.parametrize("path", [
    _docling_tables, _table_rows, _block_tables, _csv_detect, _csv_generate, _csv_summary, _csv_rows,
    _excel_detect, _excel_generate, _excel_summary, _excel_rows,
])


@PATHS
@CANNOT_SERVE_NOW
async def test_the_record_waits_for_a_provider_that_cannot_serve_now(
    path: Callable[[object], Awaitable[object]], error: Callable[[], Exception],
) -> None:
    with _record(), pytest.raises(Exception) as raised:
        await path(_Down(error))

    wait = provider_rate_limit_wait if error is throttled else provider_refusal_wait
    assert wait(raised.value) == WAIT_S


@pytest.mark.parametrize("kind", ["csv", "xlsx"])
@CANNOT_SERVE_NOW
async def test_a_file_read_in_the_indexer_itself_hands_the_wait_on(kind: str, error: Callable[[], Exception]) -> None:
    """With no parsing service the processor wraps what a parser raises: the wait must still be found in it."""
    proc = _processor(_graph(f"a.{kind}", kind, "text/csv"))
    proc._pipeline = MagicMock(return_value=MagicMock(apply=AsyncMock()))
    proc._get_llm_for_role = AsyncMock(return_value=(_Down(error), {}))
    proc.parsers |= {"csv": CSVParser(MagicMock()), "xlsx": ExcelParser(LOG, MagicMock())}
    if kind == "csv":
        events = proc.process_delimited_document("a.csv", "rec-1", b"Name,Offset\nREG1,0x01\nREG2,0x02\n", "vr-1")
    else:
        book = Workbook()
        for row in _grid(1):
            book.active.append(row)
        book.save(raw := io.BytesIO())
        events = proc.process_excel_document("a.xlsx", "rec-1", 1, "src", "org-1", raw.getvalue(), "vr-1")

    with _record(), pytest.raises(DocumentProcessingError) as raised:
        _ = [e async for e in events]

    assert (provider_rate_limit_wait if error is throttled else provider_refusal_wait)(raised.value) == WAIT_S
    proc._pipeline.return_value.apply.assert_not_awaited()  # nothing is stored as complete


@pytest.mark.parametrize("path", [p for p in PATHS.args[1] if p is not _block_tables])
async def test_a_call_that_was_sent_and_failed_keeps_its_plain_text(path: Callable[[object], Awaitable[object]]) -> None:
    """The block path raises when all its tables fail, as before: ``test_block_tables_keep_...`` covers it."""
    with _record():
        assert await path(_Down(failed_after_sending))


@pytest.mark.parametrize("path", [p for p in PATHS.args[1] if p is not _block_tables])
@CANNOT_SERVE_NOW
async def test_with_no_record_in_flight_a_table_keeps_its_plain_text(
    path: Callable[[object], Awaitable[object]], error: Callable[[], Exception],
) -> None:
    """A file read in a chat has nothing to requeue: it is answered with plain rows, as before."""
    assert await path(_Down(error))


@pytest.mark.parametrize("path", [p for p in PATHS.args[1] if p is not _block_tables])
@CANNOT_SERVE_NOW
async def test_a_record_whose_retry_would_pay_twice_keeps_its_plain_text(
    path: Callable[[object], Awaitable[object]], error: Callable[[], Exception],
) -> None:
    with _record() as run:
        run.unstored = 1
        assert await path(_Down(error))


@CANNOT_SERVE_NOW
async def test_with_storing_off_the_record_waits_only_until_it_has_paid_for_an_answer(
    error: Callable[[], Exception], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``PAID_CACHE_WRITE`` off a retry finds nothing of what this run paid for."""
    monkeypatch.setenv("PAID_CACHE_WRITE", "off")
    grids = [_grid(1), _grid(2)]
    with _record(), pytest.raises(RecordMustWait):
        await table_enrichment.enrich_tables(_failing_from(1, error), grids, logger=LOG, max_concurrent=1)  # type: ignore[arg-type]
    with _record():
        done, plain = await table_enrichment.enrich_tables(_failing_from(2, error), grids, logger=LOG, max_concurrent=1)  # type: ignore[arg-type]
    assert not done.degraded and plain.failed


async def test_with_the_paid_cache_off_a_table_keeps_its_plain_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CACHE", "off")
    with record_in_flight():
        assert start_run("rev-1", "index") is None
        assert await _docling_tables(_Down(throttled))


# --- Some tables done, then the provider stops --------------------------------------------------------------------------


@CANNOT_SERVE_NOW
async def test_one_throttled_block_table_of_several_makes_the_record_wait(error: Callable[[], Exception]) -> None:
    with _record(), pytest.raises(RecordMustWait):
        await table_enrichment.enhance_tables_with_llm(
            _blocks(3), MagicMock(), LOG, llm=_failing_from(3, error), max_concurrent_tables=1,  # type: ignore[arg-type]
        )


async def test_block_tables_keep_plain_text_for_one_that_was_sent_and_failed() -> None:
    model = FakeTableModel(lambda _k, _ids, n: "nonretryable" if n == 2 else "ok", stop=failed_after_sending())
    with _record():
        stats = await table_enrichment.enhance_tables_with_llm(
            _blocks(3), MagicMock(), LOG, llm=model, max_concurrent_tables=1,  # type: ignore[arg-type]
        )
    assert (stats.succeeded, stats.failed) == (2, 1)


async def test_a_throttled_row_batch_of_a_large_table_makes_the_record_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEXING_TABLE_ROW_BATCH_SIZE", "10")
    model = FakeTableModel(lambda kind, _ids, _n: "nonretryable" if kind == "rows" else "ok", stop=throttled())
    with _record(), pytest.raises(RecordMustWait):
        await table_enrichment.enrich_table_grid(model, [HEAD, *make_rows(40)], logger=LOG, known_header_row_count=1)  # type: ignore[arg-type]


@CANNOT_SERVE_NOW
async def test_an_unreadable_reply_whose_correction_is_not_served_is_not_bought_again(
    error: Callable[[], Exception], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With storing off nothing of the first reply is kept: the table gets plain text instead of a second bill for it."""
    monkeypatch.setenv("PAID_CACHE_WRITE", "off")

    class _Unreadable(_Down):
        async def ainvoke(self, messages: list, **kw: object) -> object:
            if self.calls == 0:
                self.calls += 1
                return MagicMock(content="not json {", response_metadata={}, additional_kwargs={})
            return await super().ainvoke(messages, **kw)

    with _record() as run:
        [table] = await table_enrichment.enrich_tables(_Unreadable(error), [_grid(1)], logger=LOG)  # type: ignore[arg-type]
    assert table.degraded and run.unstored


async def test_an_answer_the_store_failed_to_keep_is_not_bought_again(
    store: MemoryResultStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "put", AsyncMock(side_effect=OSError("the store is down")))
    with _record():
        done, plain = await table_enrichment.enrich_tables(
            _failing_from(2, throttled), [_grid(1), _grid(2)], logger=LOG, max_concurrent=1,  # type: ignore[arg-type]
        )
    assert not done.degraded and plain.failed


async def test_a_reply_not_worth_storing_does_not_stop_the_record_from_waiting() -> None:
    """A model that leaves a row out is asked again on the retry; every whole answer is stored, so the retry gets further."""
    model = FakeTableModel(lambda _k, _ids, n: "skip:1" if n == 1 else "nonretryable", stop=throttled())
    with _record(), pytest.raises(RecordMustWait):
        await table_enrichment.enrich_tables(model, [_grid(1), _grid(2)], logger=LOG, max_concurrent=1)  # type: ignore[arg-type]


async def test_the_queued_row_batches_of_a_sheet_never_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEXING_TABLE_ROW_BATCH_SIZE", "1")
    parser = _excel(MagicMock())
    parser.workbook = MagicMock(sheetnames=["S"])
    rows = [[{"header": "Name", "value": f"REG{i}", "row": i}] for i in range(30)]
    monkeypatch.setattr(parser, "get_tables_in_sheet", AsyncMock(return_value=[{**_SHEET_TABLE, "data": rows}]))
    monkeypatch.setattr(parser, "get_table_summary", AsyncMock(return_value="Registers"))
    started = 0

    async def get_rows_text(_batch: list, _summary: str, **_kw: object) -> list[str]:
        nonlocal started
        started += 1
        if started == 10:
            raise RecordMustWait(throttled())
        await asyncio.Event().wait()
        return []

    monkeypatch.setattr(parser, "get_rows_text", get_rows_text)
    with _record(), pytest.raises(RecordMustWait):
        await parser.process_sheet_with_summaries(MagicMock(), "S", [0])
    assert started == 10


async def test_the_tables_in_flight_are_cancelled_and_the_queued_ones_never_start() -> None:
    started: list[int] = []
    cancelled: list[int] = []

    class _Model:
        model_name = "m"

        async def ainvoke(self, messages: list, **_kw: object) -> object:
            table = next(t for t in range(1, 9) if f"0x{t:X}00" in messages[-1].content)
            started.append(table)
            if table == 2:
                await asyncio.sleep(0)
                raise throttled()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(table)
                raise
            return None

    with _record(), pytest.raises(RecordMustWait):
        await table_enrichment.enrich_tables(_Model(), [_grid(t) for t in range(1, 9)], logger=LOG, max_concurrent=3)  # type: ignore[arg-type]

    assert sorted(started) == [1, 2, 3]
    assert sorted(cancelled) == [1, 3]


# --- What a retry costs -------------------------------------------------------------------------------------------------


async def test_each_retry_reuses_the_tables_already_paid_for_and_the_record_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    """35 tables against a provider that serves 10 calls a window and then answers 429 with ``Retry-After: 120``."""
    grids = [_grid(t) for t in range(1, 36)]
    answered = throttles = deliveries = 0
    results = None
    while results is None:
        deliveries += 1
        assert deliveries <= 10
        window = 10

        def behave(_kind: str, _ids: list[str], _n: int) -> str:
            nonlocal window, answered, throttles
            if window == 0:
                throttles += 1
                return "nonretryable"
            window -= 1
            answered += 1
            return "ok"

        _use_gateway(monkeypatch, LLMGateway(4))  # a new window: the real gateway turns the 429 into the wait
        model = FakeTableModel(behave, stop=openai_error(429, headers={"retry-after": "120"}))
        with _record():
            try:
                results = await table_enrichment.enrich_tables(model, grids, logger=LOG)  # type: ignore[arg-type]
            except RecordMustWait as wait:
                assert provider_rate_limit_wait(wait) == WAIT_S

    assert not any(r.degraded for r in results)
    assert deliveries == 4
    # Bought once each, but for an answer of a table that was in flight when the throttle came.
    assert 35 <= answered <= 35 + 3 * (deliveries - 1)
