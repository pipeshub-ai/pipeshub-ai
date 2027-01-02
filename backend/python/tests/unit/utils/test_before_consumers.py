"""Steps a service runs before its message consumers start (app/utils/before_consumers.py)."""

import ast
import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.utils.before_consumers import (
    clear_before_consumers,
    register_before_consumers,
    run_before_consumers,
)

INDEXING_MAIN = Path(__file__).resolve().parents[3] / "app" / "indexing_main.py"


@pytest.fixture(autouse=True)
def _no_steps() -> Iterator[None]:
    clear_before_consumers()
    yield
    clear_before_consumers()


@pytest.mark.asyncio
async def test_the_steps_run_in_order_with_the_container() -> None:
    seen: list[tuple[str, object]] = []

    async def first(container: object) -> None:
        seen.append(("first", container))

    async def second(container: object) -> None:
        seen.append(("second", container))

    register_before_consumers("indexing", first)
    register_before_consumers("indexing", second)
    container = object()

    await run_before_consumers("indexing", container)

    assert seen == [("first", container), ("second", container)]


@pytest.mark.asyncio
async def test_a_step_registered_twice_runs_once_and_other_services_are_not_affected() -> None:
    calls: list[str] = []

    async def step(_container: object) -> None:
        calls.append("step")

    register_before_consumers("indexing", step)
    register_before_consumers("indexing", step)

    await run_before_consumers("query", object())
    assert calls == []
    await run_before_consumers("indexing", object())
    assert calls == ["step"]


@pytest.mark.asyncio
async def test_the_call_returns_only_once_a_waiting_step_is_done() -> None:
    entered = asyncio.Event()
    ready = asyncio.Event()

    async def waits(_container: object) -> None:
        entered.set()
        await ready.wait()

    register_before_consumers("indexing", waits)
    run = asyncio.create_task(run_before_consumers("indexing", object()))
    await asyncio.wait_for(entered.wait(), timeout=1)
    assert not run.done()

    ready.set()
    await asyncio.wait_for(run, timeout=1)


@pytest.mark.asyncio
async def test_a_step_that_raises_stops_the_run() -> None:
    after: list[str] = []

    async def fails(_container: object) -> None:
        raise RuntimeError("not ready")

    async def later(_container: object) -> None:
        after.append("later")

    register_before_consumers("indexing", fails)
    register_before_consumers("indexing", later)

    with pytest.raises(RuntimeError):
        await run_before_consumers("indexing", object())
    assert after == []


def _awaited_call_names(func: ast.AsyncFunctionDef) -> list[tuple[str, int]]:
    names: list[tuple[str, int]] = []
    for node in ast.walk(func):
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            target = node.value.func
            name = target.id if isinstance(target, ast.Name) else getattr(target, "attr", "")
            names.append((name, node.lineno))
    return names


def test_the_indexing_lifespan_runs_the_steps_before_it_starts_its_consumers() -> None:
    tree = ast.parse(INDEXING_MAIN.read_text())
    # The function that starts the consumers, whatever its name: the lifespan, or the start half it awaits.
    start, calls = next(
        (node, calls)
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and "start_kafka_consumers" in dict(calls := _awaited_call_names(node))
    )
    steps = [line for name, line in calls if name == "run_before_consumers"]
    consumers = [line for name, line in calls if name == "start_kafka_consumers"]

    assert len(steps) == 1, "the indexing lifespan runs the before-consumers steps exactly once"
    assert steps[0] < min(consumers)
    step_call = next(
        node.value
        for node in ast.walk(start)
        if isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and getattr(node.value.func, "id", None) == "run_before_consumers"
    )
    assert isinstance(step_call.args[0], ast.Constant) and step_call.args[0].value == "indexing"
