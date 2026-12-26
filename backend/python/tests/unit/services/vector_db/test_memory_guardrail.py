"""The memory guardrail: a report per tick, one WARNING per shortfall (not per tick), a no-op on stores without a report."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest

from app.services.vector_db import memory_guardrail as mg
from app.services.vector_db.models import VectorDBMemoryReport
from app.services.vector_db.qdrant.memory_sizing import (
    GIB,
    STATUS_INSUFFICIENT,
    STATUS_OK,
    STATUS_UNKNOWN,
)
from app.utils.logger import log_record_fields
from tests.support.platform_event_capture import event_calls

LOGGER = logging.getLogger("tests.memory_guardrail")


def _report(status: str, *, index_gib: float = 9.0, available_gib: float | None = 6.0,
            source: str | None = "configured", write_status: str | None = None,
            recommendation: str | None = None) -> VectorDBMemoryReport:
    index = int(index_gib * GIB)
    return VectorDBMemoryReport(
        status=status, needed_bytes=index + 2 * GIB, index_bytes=index, base_bytes=2 * GIB,
        available_bytes=None if available_gib is None else int(available_gib * GIB),
        available_source=source, points=5_000_000, nodes=1,
        write_needed_bytes=index + 3 * GIB, write_status=write_status, recommendation=recommendation,
    )


def _events(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == event]


@pytest.fixture
def guard(caplog: pytest.LogCaptureFixture) -> mg.MemoryGuardrail:
    caplog.set_level(logging.DEBUG, logger=LOGGER.name)
    return mg.MemoryGuardrail(LOGGER, store="qdrant")


def test_a_shortfall_warns_once_and_names_what_to_raise(guard, caplog) -> None:
    for _ in range(3):
        guard.observe(_report(STATUS_INSUFFICIENT))

    (warning,) = _events(caplog, "vector_db.memory_insufficient")
    assert warning.levelno == logging.WARNING
    fields = log_record_fields(warning)
    assert fields["limit_env"] == "QDRANT_MEMORY_LIMIT"
    assert fields["helm_value"] == "qdrant.resources.limits.memory"
    assert fields["docs"] == "docs/deployment/vector-db-sizing.md"
    assert fields["needed_gib"] == 11.0 and fields["available_gib"] == 6.0
    assert len(_events(caplog, "vector_db.memory_report")) == 3


def test_a_limit_below_the_base_warns_once_with_the_base_figure(guard, caplog) -> None:
    for _ in range(3):
        guard.observe(_report(STATUS_INSUFFICIENT, index_gib=0.08, available_gib=1.5))

    (warning,) = _events(caplog, "vector_db.memory_insufficient")
    fields = log_record_fields(warning)
    assert fields["base_bytes"] == 2 * GIB and fields["available_gib"] == 1.5


def test_fitting_again_says_so_once_and_a_new_shortfall_warns_again(guard, caplog) -> None:
    guard.observe(_report(STATUS_INSUFFICIENT))
    guard.observe(_report(STATUS_OK, available_gib=16))
    guard.observe(_report(STATUS_OK, available_gib=16))
    guard.observe(_report(STATUS_INSUFFICIENT))

    assert len(_events(caplog, "vector_db.memory_insufficient")) == 2
    (recovered,) = _events(caplog, "vector_db.memory_recovered")
    assert recovered.levelno == logging.INFO


def test_ok_from_the_start_never_warns(guard, caplog) -> None:
    guard.observe(_report(STATUS_OK, available_gib=16))
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert not _events(caplog, "vector_db.memory_recovered")


def test_an_unknown_report_neither_clears_a_shortfall_nor_repeats_its_hint(guard, caplog) -> None:
    guard.observe(_report(STATUS_INSUFFICIENT))
    guard.observe(_report(STATUS_UNKNOWN, available_gib=None, source=None))
    guard.observe(_report(STATUS_INSUFFICIENT))
    assert len(_events(caplog, "vector_db.memory_insufficient")) == 1
    assert not _events(caplog, "vector_db.memory_limit_unknown")


def test_no_stated_limit_on_a_large_index_hints_once(guard, caplog) -> None:
    for _ in range(2):
        guard.observe(_report(STATUS_UNKNOWN, available_gib=None, source=None))
    (hint,) = _events(caplog, "vector_db.memory_limit_unknown")
    assert hint.levelno == logging.INFO and log_record_fields(hint)["limit_env"] == "QDRANT_MEMORY_LIMIT"


def test_no_stated_limit_on_a_small_index_stays_quiet(guard, caplog) -> None:
    guard.observe(_report(STATUS_UNKNOWN, index_gib=0.2, available_gib=None, source=None))
    assert not _events(caplog, "vector_db.memory_limit_unknown")


def test_a_failing_report_warns_on_the_first_failure_in_a_row_only(guard, caplog) -> None:
    guard.failed(ConnectionError("refused"))
    guard.failed(ConnectionError("refused"))
    guard.observe(_report(STATUS_OK, available_gib=16))
    guard.failed(ConnectionError("refused"))

    levels = [r.levelno for r in _events(caplog, "vector_db.memory_report") if log_record_fields(r).get("outcome") == "failure"]
    assert levels == [logging.WARNING, logging.DEBUG, logging.WARNING]


def test_each_report_is_announced_with_its_figures(guard) -> None:
    with event_calls("vector_db.memory.reported") as reported:
        guard.observe(_report(STATUS_INSUFFICIENT))
        kwargs = reported.call_args.kwargs
        assert kwargs["store"] == "qdrant"
        assert kwargs["insufficient"] is True
        assert kwargs["available_bytes"] == 6 * GIB
        assert kwargs["available_source"] == "configured"
        assert kwargs["needed_bytes"] == 11 * GIB
        assert kwargs["write_needed_bytes"] == 12 * GIB
        assert kwargs["write_insufficient"] is False

        guard.observe(_report(STATUS_UNKNOWN, available_gib=None, source=None))
        kwargs = reported.call_args.kwargs
        assert kwargs["insufficient"] is False
        assert kwargs["available_bytes"] is None


def test_the_plugin_gauges_follow_the_report() -> None:
    from app.plugins.telemetry.modules import vector_memory_metrics as metrics

    with patch.object(metrics, "VECTOR_DB_MEMORY_INSUFFICIENT") as insufficient, \
            patch.object(metrics, "VECTOR_DB_MEMORY_AVAILABLE") as available, \
            patch.object(metrics, "VECTOR_DB_MEMORY_NEEDED") as needed, \
            patch.object(metrics, "VECTOR_DB_MEMORY_WRITE_NEEDED") as write_needed, \
            patch.object(metrics, "VECTOR_DB_MEMORY_WRITE_INSUFFICIENT") as write_insufficient:
        metrics.export_report(
            "qdrant", needed_bytes=float(11 * GIB), index_bytes=0.0, points=0.0, insufficient=True,
            available_bytes=float(6 * GIB), available_source="configured",
            write_needed_bytes=float(12 * GIB), write_insufficient=True,
        )
        insufficient.set.assert_called_with("qdrant", value=1.0)
        available.set.assert_called_with("qdrant", "configured", value=float(6 * GIB))
        needed.set.assert_called_with("qdrant", value=float(11 * GIB))
        write_needed.set.assert_called_with("qdrant", value=float(12 * GIB))
        write_insufficient.set.assert_called_with("qdrant", value=1.0)

        available.reset_mock()
        metrics.export_report(
            "qdrant", needed_bytes=float(11 * GIB), index_bytes=0.0, points=0.0, insufficient=False,
            available_bytes=None, available_source=None, write_needed_bytes=None, write_insufficient=False,
        )
        available.clear.assert_called_once()
        available.set.assert_not_called()
        insufficient.set.assert_called_with("qdrant", value=0.0)
        write_needed.set.assert_called_once()
        write_insufficient.set.assert_called_with("qdrant", value=0.0)


@pytest.mark.parametrize(("raw", "expected"), [
    (None, 3600.0), ("", 3600.0), ("900", 900.0), ("5", 60.0), ("0", None),
    ("-1", 3600.0), ("soon", 3600.0), ("nan", 3600.0), ("1e309", 3600.0), ("inf", 3600.0),
])
def test_the_interval_reads_the_env(raw, expected, monkeypatch) -> None:
    monkeypatch.delenv(mg.CHECK_INTERVAL_ENV, raising=False)
    if raw is not None:
        monkeypatch.setenv(mg.CHECK_INTERVAL_ENV, raw)
    assert mg.check_interval_s() == expected


async def test_a_store_without_a_report_is_a_no_op_after_the_first_tick(guard, caplog) -> None:
    provider = AsyncMock()
    provider.memory_report.return_value = None
    get = AsyncMock(return_value=provider)

    await mg.check_once(guard, get)
    await mg.check_once(guard, get)

    assert guard.unsupported
    provider.memory_report.assert_awaited_once()
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]


async def test_a_provider_that_cannot_open_is_a_failure_not_a_crash(guard, caplog) -> None:
    get = AsyncMock(side_effect=ConnectionError("down"))
    await mg.check_once(guard, get)
    assert not guard.unsupported
    (line,) = _events(caplog, "vector_db.memory_report")
    assert line.levelno == logging.WARNING


async def test_the_loop_reports_now_skips_other_workers_and_closes_its_client(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER.name)
    provider = AsyncMock()
    provider.memory_report.return_value = _report(STATUS_INSUFFICIENT)
    opened = asyncio.Event()

    async def make() -> AsyncMock:
        opened.set()
        return provider

    task = asyncio.create_task(mg.run_memory_guardrail(make, logger=LOGGER, store="qdrant", interval_s=3600))
    await asyncio.wait_for(opened.wait(), 5)
    for _ in range(50):
        if _events(caplog, "vector_db.memory_insufficient"):
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _events(caplog, "vector_db.memory_insufficient")
    provider.disconnect.assert_awaited_once()

    make_other = AsyncMock()
    other = asyncio.create_task(mg.run_memory_guardrail(
        make_other, logger=LOGGER, store="qdrant", interval_s=3600, should_run=lambda: False))
    await asyncio.sleep(0.05)
    other.cancel()
    with pytest.raises(asyncio.CancelledError):
        await other
    make_other.assert_not_awaited()


async def test_observers_see_each_report_and_a_failing_one_is_contained(guard, caplog) -> None:
    report = _report("insufficient")
    provider = AsyncMock()
    provider.memory_report.return_value = report
    get = AsyncMock(return_value=provider)
    seen: list[tuple] = []

    async def broken(rep, prov) -> None:
        raise RuntimeError("observer bug")

    async def records(rep, prov) -> None:
        seen.append((rep, prov))

    await mg.check_once(guard, get, (broken, records))

    assert seen == [(report, provider)]
    (line,) = _events(caplog, "vector_db.memory_report.observer")
    assert line.levelno == logging.WARNING


async def test_observers_are_not_called_without_a_report(guard) -> None:
    provider = AsyncMock()
    provider.memory_report.return_value = None
    observer = AsyncMock()
    await mg.check_once(guard, AsyncMock(return_value=provider), (observer,))
    observer.assert_not_awaited()


async def test_a_hung_observer_is_cut_off_and_the_next_still_runs(guard, caplog, monkeypatch) -> None:
    monkeypatch.setattr(mg, "OBSERVER_TIMEOUT_S", 0.01)
    provider = AsyncMock()
    provider.memory_report.return_value = _report("insufficient")
    seen: list[object] = []

    async def hangs(rep, prov) -> None:
        await asyncio.sleep(60)

    async def records(rep, prov) -> None:
        seen.append(rep)

    await mg.check_once(guard, AsyncMock(return_value=provider), (hangs, records))

    assert len(seen) == 1
    (line,) = _events(caplog, "vector_db.memory_report.observer")
    assert line.levelno == logging.WARNING


def _cold_report() -> VectorDBMemoryReport:
    from app.services.vector_db.models import CollectionMemoryFootprint
    from app.services.vector_db.qdrant.memory_sizing import STATUS_LAYOUT_COLD

    cold = CollectionMemoryFootprint(
        name="records", points=3_670_000, quantization="turbo", always_ram=False,
        quantized_vectors_bytes=1_409_280_000, hnsw_bytes=293_600_000, sparse_index_bytes=0, payload_index_bytes=0,
        cold_hot_path=("hnsw", "quantized"), cold_hot_path_bytes=1_409_280_000 + 293_600_000,
    )
    report = _report(STATUS_LAYOUT_COLD, index_gib=1.6)
    report.collections = [cold]
    return report


def test_a_cold_working_set_warns_once_at_start_up_and_names_the_fix(guard, caplog) -> None:
    for _ in range(3):
        guard.observe(_cold_report())
    (warning,) = _events(caplog, "vector_db.layout_cold_hot_path")
    assert warning.levelno == logging.WARNING
    fields = log_record_fields(warning)
    assert fields["collections"] == "records:hnsw+quantized"
    assert fields["cold_bytes"] == 1_409_280_000 + 293_600_000
    assert "VECTOR_MEMORY_QUANTIZED=pinned" in fields["fix"] and "1.19" in fields["fix"]
    # Plan mode only logs: the fix must not promise a rewrite there.
    assert "VECTOR_STORAGE_AUTOTUNE=auto" in fields["fix"] and "not off" not in fields["fix"]
    # Not a shortfall: the limit holds the working set, it is the layout that reads it from disk.
    assert not _events(caplog, "vector_db.memory_insufficient")
    guard.observe(_report(STATUS_OK, available_gib=16))
    assert len(_events(caplog, "vector_db.layout_hot_path_warm")) == 1


def test_short_for_writes_warns_once_and_names_the_cap(guard, caplog) -> None:
    for _ in range(3):
        guard.observe(_report(STATUS_OK, index_gib=1.5, available_gib=4, write_status=STATUS_INSUFFICIENT,
                              recommendation="cap_segments"))
    (warning,) = _events(caplog, "vector_db.memory_insufficient_for_writes")
    assert warning.levelno == logging.WARNING
    fields = log_record_fields(warning)
    assert fields["cap_env"] == "QDRANT_MAX_SEGMENT_SIZE_KB" and fields["recommendation"] == "cap_segments"
    assert fields["write_needed_gib"] == 4.5 and fields["available_gib"] == 4.0
    # Search fits, so its own warning stays quiet.
    assert not _events(caplog, "vector_db.memory_insufficient")


def test_short_for_writes_without_a_fix_names_no_cap(guard, caplog) -> None:
    guard.observe(_report(STATUS_OK, index_gib=1.5, available_gib=4, write_status=STATUS_INSUFFICIENT))
    (warning,) = _events(caplog, "vector_db.memory_insufficient_for_writes")
    assert "cap_env" not in log_record_fields(warning)


def test_fitting_writes_again_says_so_once(guard, caplog) -> None:
    guard.observe(_report(STATUS_OK, write_status=STATUS_INSUFFICIENT))
    guard.observe(_report(STATUS_OK, write_status=STATUS_OK))
    guard.observe(_report(STATUS_OK, write_status=STATUS_OK))
    (recovered,) = _events(caplog, "vector_db.memory_recovered_for_writes")
    assert recovered.levelno == logging.INFO
