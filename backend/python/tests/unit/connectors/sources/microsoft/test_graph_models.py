"""The Graph SDK's models are loaded once, in a thread, while the event loop keeps running."""

import asyncio
import sys
import threading

import pytest

from app.connectors.sources.microsoft.common import graph_models


class _SlowEntity:
    """Stands in for the SDK's ``Entity``: its load lasts until the test lets it finish."""

    threads: list[int]
    started: threading.Event
    finish: threading.Event

    def get_field_deserializers(self) -> dict[str, object]:
        self.threads.append(threading.get_ident())
        self.started.set()
        assert self.finish.wait(10), "the event loop did not run while the models were loading"
        return {}


@pytest.fixture
def slow_entity(monkeypatch: pytest.MonkeyPatch) -> type[_SlowEntity]:
    monkeypatch.setattr(_SlowEntity, "threads", [], raising=False)
    monkeypatch.setattr(_SlowEntity, "started", threading.Event(), raising=False)
    monkeypatch.setattr(_SlowEntity, "finish", threading.Event(), raising=False)
    monkeypatch.setattr(graph_models, "Entity", _SlowEntity)
    monkeypatch.setattr(graph_models, "_loaded", False)
    return _SlowEntity


async def test_the_loop_runs_during_the_load_and_callers_share_it(slow_entity: type[_SlowEntity]) -> None:
    async def finish_from_the_loop() -> None:
        while not slow_entity.started.is_set():  # noqa: ASYNC110 - set by the loading thread, not by the loop
            await asyncio.sleep(0)
        slow_entity.finish.set()

    await asyncio.gather(*(graph_models.load_graph_models() for _ in range(3)), finish_from_the_loop())
    await graph_models.load_graph_models()

    assert len(slow_entity.threads) == 1
    assert slow_entity.threads[0] != threading.get_ident()


async def test_a_failed_load_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    class _FailsOnce:
        def get_field_deserializers(self) -> dict[str, object]:
            calls.append(1)
            if len(calls) == 1:
                raise ImportError("no such model")
            return {}

    monkeypatch.setattr(graph_models, "Entity", _FailsOnce)
    monkeypatch.setattr(graph_models, "_loaded", False)

    with pytest.raises(ImportError):
        await graph_models.load_graph_models()
    await graph_models.load_graph_models()

    assert len(calls) == 2


async def test_the_real_sdk_has_its_entity_models_loaded_afterwards(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph_models, "_loaded", False)

    await graph_models.load_graph_models()

    assert "msgraph.generated.models.security.ediscovery_estimate_operation" in sys.modules
