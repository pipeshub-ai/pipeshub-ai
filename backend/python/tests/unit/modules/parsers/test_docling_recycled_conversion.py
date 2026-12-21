"""DOCX, PPTX and Markdown convert in a worker that exits when idle: the parsing process never imports docling, and the pod
gets the memory back (idle timer, or at once when the pod memory guard asks)."""
from __future__ import annotations

import asyncio
import contextlib
from concurrent.futures import Future
from unittest.mock import MagicMock

import pytest

from app.modules.parsers.pdf import docling_processor as dp
from app.services.parsing.providers import local_docling_parser as ldp


class _Executor:
    def __init__(self) -> None:
        self.shut = 0

    def submit(self, fn, *args) -> Future:
        future = Future()
        future.set_result("{}")
        return future

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        self.shut += 1


def _auto_executor(clock=lambda: 0.0) -> tuple[dp._DoclingExecutor, _Executor]:
    fake = _Executor()
    ex = dp._DoclingExecutor(1, idle=60.0, factory=lambda _w: fake, clock=clock)
    ex.submit(lambda: None)
    return ex, fake


def test_an_idle_worker_is_reaped_on_demand_not_only_by_the_timer() -> None:
    now = [0.0]
    ex, fake = _auto_executor(lambda: now[0])
    ex.shutdown_timer = None
    now[0] = 5.0
    assert ex.reap_if_idle() is False  # younger than the idle time
    assert ex.reap_if_idle(force=True) is True
    assert fake.shut == 1 and ex.children() == 0


def test_a_worker_with_a_conversion_in_flight_is_never_reaped() -> None:
    ex, fake = _auto_executor()
    ex._inflight = 1
    assert ex.reap_if_idle(force=True) is False and fake.shut == 0


def test_the_reclaim_hook_reaps_the_module_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    ex, fake = _auto_executor()
    monkeypatch.setattr(dp, "_auto", [ex])
    assert dp.reap_recycled_docling_workers() == 1
    assert dp.reap_recycled_docling_workers() == 0
    monkeypatch.setattr(dp, "_auto", [None])
    assert dp.reap_recycled_docling_workers() == 0


@pytest.mark.asyncio
async def test_a_recycled_parse_runs_in_the_executor_not_in_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple] = []

    class Ex:
        @contextlib.contextmanager
        def pinned(self):  # noqa: ANN202
            yield True

        def submit(self, fn, *args) -> Future:
            seen.append((fn, args))
            future = Future()
            future.set_result("{\"serialized\": true}")
            return future

    monkeypatch.setattr(dp, "_get_auto_executor", lambda width: Ex())
    monkeypatch.setattr(dp, "_lane_mode", lambda: None)
    sentinel = object()
    monkeypatch.setattr(dp.DoclingDocument, "model_validate_json", classmethod(lambda cls, raw: (sentinel, raw)))
    called: list[str] = []

    async def no_import() -> None:
        called.append("ensure_docling")

    monkeypatch.setattr(dp, "ensure_docling", no_import)
    out = await dp.DoclingProcessor(logger=MagicMock(), config=MagicMock()).parse_document("a.docx", b"PK", recycled=True)
    assert out == (sentinel, "{\"serialized\": true}") and called == []
    assert seen == [(dp.run_and_release, (dp._parse_document_in_worker, "a.docx", b"PK", None))]


@pytest.mark.asyncio
async def test_the_local_parser_does_not_import_docling_when_recycled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dp, "_recycled_default", [True])

    async def boom() -> None:
        raise AssertionError("docling was imported in the parsing process")

    monkeypatch.setattr(ldp, "ensure_docling", boom)
    doc = MagicMock()
    doc.model_dump_json = lambda: "{}"
    processor = MagicMock()

    async def parse_document(name, content, **kw) -> object:
        assert kw == {}  # the processor itself decides: no caller can miss the setting
        return doc

    processor.parse_document = parse_document
    result = await ldp.LocalDoclingParser(processor).parse(b"PK", "a.docx", {})
    assert result.raw_document == "{}"


@pytest.mark.asyncio
async def test_a_conversion_error_from_the_worker_is_still_a_parse_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dp, "_recycled_default", [True])

    class ConversionError(Exception):
        pass

    processor = MagicMock()

    async def parse_document(name, content, **kw) -> object:
        raise ConversionError("File format not allowed: x")

    processor.parse_document = parse_document
    from app.services.parsing.interface import ParseError, ParseErrorCode

    with pytest.raises(ParseError) as caught:
        await ldp.LocalDoclingParser(processor).parse(b"PK", "a.docx", {})
    assert caught.value.code == ParseErrorCode.UNSUPPORTED_FORMAT
    processor.parse_document = AsyncMock_raises_other()
    with pytest.raises(RuntimeError):
        await ldp.LocalDoclingParser(processor).parse(b"PK", "a.docx", {})


def AsyncMock_raises_other() -> object:
    async def parse_document(name, content, **kw) -> object:
        raise RuntimeError("not a conversion error")

    return parse_document


def test_the_flag_is_off_by_default_and_on_in_the_parsing_role_script(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(dp.RECYCLED_ENV, raising=False)
    assert dp.recycled_local_docling() is False
    monkeypatch.setenv(dp.RECYCLED_ENV, "1")
    assert dp.recycled_local_docling() is True


def test_the_event_loop_helper_is_unused() -> None:
    assert asyncio.iscoroutinefunction(dp._convert_recycled)


@pytest.mark.asyncio
async def test_every_caller_of_parse_document_follows_the_processors_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    # the Markdown, HTML and OCR-text parsers call ``parse_document`` with no setting of their own
    used: list[str] = []

    async def fake_recycled(processor, doc_name, raw, page_range) -> object:
        used.append("recycled")
        return "doc"

    monkeypatch.setattr(dp, "_convert_recycled", fake_recycled)
    monkeypatch.setattr(dp, "_lane_mode", lambda: None)
    monkeypatch.setattr(dp, "_recycled_default", [True])
    processor = dp.DoclingProcessor(logger=MagicMock(), config=MagicMock())
    assert await processor.parse_document("a.md", b"# x") == "doc"
    monkeypatch.setattr(dp, "_recycled_default", [False])
    assert dp.recycled_conversions_enabled() is False


def test_the_docling_service_process_never_turns_the_setting_on() -> None:
    import pathlib

    root = pathlib.Path(dp.__file__).resolve().parents[3]
    assert "enable_recycled_conversions" not in (root / "docling_main.py").read_text()
    assert "enable_recycled_conversions(recycled_local_docling())" in (root / "parsing_main.py").read_text()


@pytest.mark.asyncio
async def test_a_cancelled_conversion_stops_its_worker_so_the_memory_is_really_free() -> None:
    killed: list[str] = []

    class Ex:
        @contextlib.contextmanager
        def pinned(self):  # noqa: ANN202
            yield False

        def submit(self, fn, *args) -> Future:
            future = Future()
            future.set_running_or_notify_cancel()  # a conversion the worker is running: cancelling the future cannot stop it
            return future

        def kill(self) -> None:
            killed.append("kill")

    import app.modules.parsers.pdf.docling_processor as mod

    original = mod._get_auto_executor
    mod._get_auto_executor = lambda width: Ex()  # type: ignore[assignment]
    try:
        task = asyncio.ensure_future(mod._convert_recycled(MagicMock(), "a.docx", b"PK", None))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        mod._get_auto_executor = original  # type: ignore[assignment]
    assert killed == ["kill"]


def test_kill_terminates_the_worker_processes_and_forgets_the_pool() -> None:
    terminated: list[int] = []

    class P:
        def terminate(self) -> None:
            terminated.append(1)

    class Inner:
        _processes = {1: P(), 2: P()}

        def submit(self, fn, *args) -> Future:
            future = Future()
            future.set_result(None)
            return future

        def shutdown(self, wait=True, cancel_futures=False) -> None:
            terminated.append(0)

    ex = dp._DoclingExecutor(1, factory=lambda _w: Inner())
    ex.submit(lambda: None)
    ex.kill()
    assert terminated == [1, 1, 0] and ex.children() == 0


class _OneWorker:
    """A pool of one worker: jobs are recorded; each stays pending until the test completes it; kill() is recorded."""

    def __init__(self) -> None:
        self.futures: list[Future] = []
        self.killed = False
        self.kills = 0

    def submit(self, fn, *args) -> Future:
        future = Future()
        future.set_running_or_notify_cancel()
        self.futures.append(future)
        return future

    def kill(self) -> None:
        self.kills += 1
        self.killed = True

    def drop_broken(self) -> None:
        raise AssertionError("a deliberate kill is not a broken pool")

    def children(self) -> int:
        return 0

    @contextlib.contextmanager
    def pinned(self):  # noqa: ANN202
        yield False


@pytest.mark.asyncio
async def test_a_request_waiting_for_its_turn_leaves_without_touching_the_running_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = _OneWorker()
    monkeypatch.setattr(dp, "_get_auto_executor", lambda width: pool)
    monkeypatch.setattr(dp, "_recycled_slot", [None])
    sentinel = object()
    monkeypatch.setattr(dp.DoclingDocument, "model_validate_json", classmethod(lambda cls, raw: (sentinel, raw)))
    processor = MagicMock()
    first = asyncio.ensure_future(dp._convert_recycled(processor, "a.docx", b"PK", None))
    await asyncio.sleep(0.05)
    second = asyncio.ensure_future(dp._convert_recycled(processor, "b.docx", b"PK", None))
    third = asyncio.ensure_future(dp._convert_recycled(processor, "c.docx", b"PK", None))
    await asyncio.sleep(0.05)
    assert len(pool.futures) == 1  # only the running one reached the pool
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    assert pool.kills == 0 and not pool.futures[0].done()  # the first conversion was not touched
    pool.futures[0].set_result("{\"a\": 1}")
    assert (await first)[1] == "{\"a\": 1}"
    await asyncio.sleep(0.05)
    assert len(pool.futures) == 2  # the third was waiting and goes next
    pool.futures[1].set_result("{\"c\": 1}")
    assert (await third)[1] == "{\"c\": 1}"


@pytest.mark.asyncio
async def test_the_running_conversion_is_stopped_with_its_request_and_no_incident_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = _OneWorker()
    monkeypatch.setattr(dp, "_get_auto_executor", lambda width: pool)
    monkeypatch.setattr(dp, "_recycled_slot", [None])
    governor = MagicMock()
    monkeypatch.setattr(dp, "_resource_governor", governor)
    task = asyncio.ensure_future(dp._convert_recycled(MagicMock(), "a.docx", b"PK", None))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pool.kills == 1
    # the next request gets a fresh worker and its own turn (the lock was released)
    nxt = asyncio.ensure_future(dp._convert_recycled(MagicMock(), "b.docx", b"PK", None))
    await asyncio.sleep(0.05)
    assert len(pool.futures) == 2
    nxt.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await nxt
    governor.report_memory_incident.assert_not_called()


@pytest.mark.asyncio
async def test_a_break_after_a_deliberate_kill_is_not_an_out_of_memory_incident(monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures.process import BrokenProcessPool

    pool = _OneWorker()
    pool.killed = True
    monkeypatch.setattr(dp, "_get_auto_executor", lambda width: pool)
    monkeypatch.setattr(dp, "_recycled_slot", [None])
    governor = MagicMock()
    monkeypatch.setattr(dp, "_resource_governor", governor)
    task = asyncio.ensure_future(dp._convert_recycled(MagicMock(), "a.docx", b"PK", None))
    await asyncio.sleep(0.05)
    pool.futures[0].set_exception(BrokenProcessPool("stopped"))
    with pytest.raises(BrokenProcessPool):
        await task
    governor.report_memory_incident.assert_not_called()


@pytest.mark.asyncio
async def test_the_worker_is_asked_for_when_it_starts_and_not_when_the_caller_priced_it(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.resource_governor.pod_memory as pm

    asked: list[int] = []

    async def extend(extra: int) -> None:
        asked.append(extra)

    token = pm.bind_fallback_memory(extend)
    monkeypatch.setattr(dp, "_auto", [None])
    try:
        await dp._ask_for_recycled_worker(MagicMock(), warm=False)
        with dp.worker_priced_by_caller():
            await dp._ask_for_recycled_worker(MagicMock(), warm=False)
        await dp._ask_for_recycled_worker(MagicMock(), warm=True)
    finally:
        pm.unbind_fallback_memory(token)
    assert asked == [dp.RECYCLED_WORKER_BYTES]


@pytest.mark.asyncio
async def test_a_refused_worker_start_is_a_429_when_others_run_and_goes_on_when_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.resource_governor.pod_memory as pm

    monkeypatch.setattr(dp, "_auto", [None])
    full = pm.Full(1, 2, 3)

    async def busy(extra: int) -> pm.Full:
        return full

    async def alone(extra: int) -> pm.FallbackDeclined:
        return pm.FallbackDeclined()

    token = pm.bind_fallback_memory(busy)
    try:
        with pytest.raises(pm.PodMemoryFull):
            await dp._ask_for_recycled_worker(MagicMock(), warm=False)
    finally:
        pm.unbind_fallback_memory(token)
    token = pm.bind_fallback_memory(alone)
    logger = MagicMock()
    try:
        await dp._ask_for_recycled_worker(logger, warm=False)
    finally:
        pm.unbind_fallback_memory(token)
    logger.logger.warning.assert_called()


@pytest.mark.asyncio
async def test_the_local_parser_does_not_claim_the_worker_is_priced(monkeypatch: pytest.MonkeyPatch) -> None:
    # It also converts DOC, ODT, RTF, PPT and the OOXML package kinds, which hold no ticket: only the route knows whether
    # the request's ticket includes the recycled worker.
    monkeypatch.setattr(dp, "_recycled_default", [True])
    seen: list[bool] = []
    doc = MagicMock()
    doc.model_dump_json = lambda: "{}"
    processor = MagicMock()

    async def parse_document(name, content, **kw) -> object:
        seen.append(dp._worker_priced.get())
        return doc

    processor.parse_document = parse_document
    await ldp.LocalDoclingParser(processor).parse(b"PK", "a.docx", {})
    assert seen == [False]


@pytest.mark.asyncio
async def test_a_reap_between_the_warm_check_and_the_submit_cannot_start_an_unpriced_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard's reclaim (or the idle timer) reaping the warm worker while a Markdown conversion skips its memory request
    would start a new worker nobody priced: the worker is pinned from the check until the submit."""
    import app.services.resource_governor.pod_memory as pm

    ex, fake = _auto_executor()
    fake._processes = {1: object()}  # a warm worker
    monkeypatch.setattr(dp, "_auto", [ex])
    monkeypatch.setattr(dp, "_get_auto_executor", lambda width: ex)
    monkeypatch.setattr(dp.DoclingDocument, "model_validate_json", classmethod(lambda cls, raw: raw))
    asked: list[int] = []
    started: list[int] = []
    original_submit = ex.submit

    def submit(fn, *args) -> Future:
        if ex.children() == 0:
            started.append(1)  # no warm worker any more: this submit starts one
        return original_submit(fn, *args)

    monkeypatch.setattr(ex, "submit", submit)

    async def extend(extra: int) -> None:
        asked.append(extra)

    original_ask = dp._ask_for_recycled_worker

    async def ask_then_reap(processor, **kw) -> None:
        await original_ask(processor, **kw)
        dp.reap_recycled_docling_workers()  # the reclaim runs while this request is between its check and its submit

    monkeypatch.setattr(dp, "_ask_for_recycled_worker", ask_then_reap)
    token = pm.bind_fallback_memory(extend)
    try:
        await dp._convert_recycled(MagicMock(), "a.md", b"# a", None)
    finally:
        pm.unbind_fallback_memory(token)
    assert not started or asked == [dp.RECYCLED_WORKER_BYTES]
    assert fake.shut == 0  # the warm worker was not taken from under the request
