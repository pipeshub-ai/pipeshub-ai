"""``DOCLING_PRELOAD_MODELS``: the Docling service loads its PDF models before it answers, bounded, off by default."""
from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from app.modules.parsers.pdf import docling_processor as dp
from app.services.docling import docling_service as ds


def _service(warm) -> ds.DoclingService:
    return ds.DoclingService(config_service=MagicMock(), logger=MagicMock())


@pytest.fixture(autouse=True)
def _no_docling_import(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ensure() -> None:
        return None

    monkeypatch.setattr(ds, "ensure_docling", ensure)
    monkeypatch.delenv(dp.PRELOAD_ENV, raising=False)
    monkeypatch.delenv("DOCLING_UVICORN_WORKERS", raising=False)


def _processor_with(monkeypatch: pytest.MonkeyPatch, warm) -> MagicMock:
    processor = MagicMock()
    processor.warm_up = warm
    monkeypatch.setattr(ds, "DoclingProcessor", lambda **_: processor)
    return processor


@pytest.mark.asyncio
async def test_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    async def warm() -> None:
        calls.append(1)

    _processor_with(monkeypatch, warm)
    await _service(warm).initialize()
    assert calls == []


@pytest.mark.asyncio
async def test_on_it_warms_once_before_initialize_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dp.PRELOAD_ENV, "true")
    calls: list[int] = []

    async def warm() -> None:
        await asyncio.sleep(0)
        calls.append(1)

    _processor_with(monkeypatch, warm)
    await _service(warm).initialize()
    assert calls == [1]


@pytest.mark.asyncio
async def test_a_blocking_load_ends_at_the_deadline_and_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dp.PRELOAD_ENV, "true")
    monkeypatch.setenv(dp.PRELOAD_SECONDS_ENV, "0.2")
    release = asyncio.Event()

    async def warm() -> None:
        await release.wait()

    _processor_with(monkeypatch, warm)
    service = _service(warm)
    await asyncio.wait_for(service.initialize(), timeout=3)
    assert service.processor is not None
    service.logger.error.assert_called()
    release.set()
    await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_a_failure_that_is_not_out_of_memory_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dp.PRELOAD_ENV, "true")

    async def warm() -> None:
        raise ValueError("models rejected")

    _processor_with(monkeypatch, warm)
    service = _service(warm)
    await service.initialize()
    assert service.processor is not None


@pytest.mark.asyncio
async def test_an_out_of_memory_stops_the_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dp.PRELOAD_ENV, "true")

    async def warm() -> None:
        raise MemoryError

    _processor_with(monkeypatch, warm)
    with pytest.raises(MemoryError):
        await _service(warm).initialize()


@pytest.mark.asyncio
async def test_more_than_one_docling_worker_turns_the_preload_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dp.PRELOAD_ENV, "true")
    monkeypatch.setenv("DOCLING_UVICORN_WORKERS", "2")
    calls: list[int] = []

    async def warm() -> None:
        calls.append(1)

    _processor_with(monkeypatch, warm)
    service = _service(warm)
    await service.initialize()
    assert calls == []
    service.logger.warning.assert_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("parse_workers", "preloaded"), [(2, False), (1, True)])
async def test_pdfs_converted_in_worker_processes_turn_the_preload_off(
    monkeypatch: pytest.MonkeyPatch, parse_workers: int, preloaded: bool,
) -> None:
    """With the spawn pool every PDF converts in a worker that loads its own models: the service's copy would only hold
    memory. One uvicorn worker converting in process keeps the preload."""
    monkeypatch.setenv(dp.PRELOAD_ENV, "true")
    monkeypatch.setenv("DOCLING_UVICORN_WORKERS", "1")
    monkeypatch.setattr(dp, "LOCAL_DOCLING_PARSE_WORKERS", parse_workers)
    calls: list[int] = []

    async def warm() -> None:
        calls.append(1)

    _processor_with(monkeypatch, warm)
    service = _service(warm)
    await service.initialize()
    assert calls == ([1] if preloaded else [])
    assert service.logger.warning.called is not preloaded


@pytest.mark.asyncio
async def test_the_warm_up_runs_off_the_loop_and_marks_the_models_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}
    converter = MagicMock()
    main = threading.get_ident()

    def converter_factory() -> MagicMock:
        seen["thread"] = threading.get_ident()
        return converter

    async def ensure() -> None:
        return None

    monkeypatch.setattr(dp, "ensure_docling", ensure)
    monkeypatch.setattr(dp, "_pdf_converter", converter_factory)
    monkeypatch.setattr(dp, "_models_ready", threading.Event())
    fake_base = MagicMock()
    monkeypatch.setitem(__import__("sys").modules, "docling.datamodel.base_models", fake_base)
    assert dp.models_state()["models_loaded"] is False
    await dp.DoclingProcessor(logger=MagicMock(), config=MagicMock()).warm_up()
    assert seen["thread"] != main
    converter.initialize_pipeline.assert_called_once()
    state = dp.models_state()
    assert state["models_loaded"] is True and isinstance(state["start_id"], str)


class _Standard:  # stands in for the PDF pipeline class
    pass


class _Simple:  # stands in for the DOCX/Markdown pipeline class (holds no models)
    pass


def test_models_loaded_follows_the_converter_not_only_the_preload_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """A conversion that loaded the models lazily (no preload) is reported as loaded; a DOCX-only converter is not."""
    monkeypatch.setattr(dp, "_models_ready", threading.Event())
    monkeypatch.setattr(dp, "_converter", None)
    assert dp.models_state()["models_loaded"] is False
    converter = MagicMock()
    converter.initialized_pipelines = {(_Simple, "h"): object()}
    monkeypatch.setattr(dp, "_converter", converter)
    assert dp.models_state()["models_loaded"] is False
    converter.initialized_pipelines = {(_Simple, "h"): object(), (_Standard, "h2"): object()}
    assert dp.models_state()["models_loaded"] is True
    converter.initialized_pipelines = None  # an unknown shape: not loaded, never an exception
    assert dp.models_state()["models_loaded"] is False
