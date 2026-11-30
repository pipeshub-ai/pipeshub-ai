"""Per-statement and per-record graph call metrics (app.utils.graph_call_metrics)."""
import asyncio
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from app.utils import graph_call_metrics as gcm
from app.utils import indexing_timing as timing
from tests.support.cpu_budget import thread_cpu
from tests.support.graph_call_overhead import clean_graph_metrics  # noqa: F401 (a fixture)
from tests.unit.utils._graph_call_client import FakeGraphClient


class Provider:
    """The caller a statement is named after (outside the stand-in client module)."""

    def __init__(self, client: FakeGraphClient) -> None:
        self.client = client

    async def get_widget(self, widget_id: str) -> list:
        return await self.client.run("MATCH (n) WHERE n.id = $id RETURN n", {"id": widget_id})

    async def execute_query(self, widget_id: str) -> list:  # a forwarder: the statement is named after its caller
        return await self.client.run("RETURN 1", {"id": widget_id})

    async def caller_of_forwarder(self, widget_id: str) -> list:
        return await self.execute_query(widget_id)


@pytest.fixture(autouse=True)
def _fresh(clean_graph_metrics: None) -> None:  # noqa: F811
    """Empty registry, nothing bound: whatever binding an earlier test of this worker left in its context stays out of these."""


async def _ok() -> list:
    await asyncio.sleep(0.001)
    return [{"a": 1}, {"a": 2}]


def _sink_file(tmp_path, monkeypatch) -> Path:
    """The sink path a process writes: the configured name with its pid before the extension."""
    monkeypatch.setenv("GRAPH_CALL_METRICS_SINK", str(tmp_path / "calls.jsonl"))
    return tmp_path / f"calls.{os.getpid()}.jsonl"


def _provider(behaviour=_ok) -> Provider:
    return Provider(FakeGraphClient(behaviour))


def _by_name(name_end: str) -> dict:
    (row,) = [r for r in gcm.snapshot()["statements"] if r["statement"].endswith(name_end)]
    return row


async def test_sample_names_the_provider_method_and_splits_time() -> None:
    await _provider().get_widget("w1")
    row = _by_name("Provider.get_widget")
    assert row["backend"] == "fakedb" and row["count"] == 1 and row["rows"] == 2
    assert row["server_ms"] == 2.0 and row["pool_ms"] == 1.0
    assert row["sum_ms"] >= 1.0 and row["client_ms"] >= 0.0
    assert row["p50_ms"] > 0


async def test_forwarding_method_is_named_after_its_caller() -> None:
    await _provider().caller_of_forwarder("w1")
    assert _by_name("Provider.caller_of_forwarder")["count"] == 1
    assert not [r for r in gcm.snapshot()["statements"] if r["statement"].endswith("Provider.execute_query")]


async def test_calls_outside_a_record_are_background() -> None:  # T3
    await _provider().get_widget("w1")
    counters = gcm.RecordGraphCounters("rec-1")
    token = gcm.bind_counters(counters)
    try:
        await _provider().get_widget("rec-1")
    finally:
        gcm.unbind_counters(token)
    snap = gcm.snapshot()
    assert snap["background"]["calls"] == 1
    assert counters.calls == 1 and counters.record_reads == 1


async def test_concurrent_records_get_their_own_counts() -> None:  # T4
    async def job(record_id: str, n: int) -> gcm.RecordGraphCounters:
        counters = gcm.RecordGraphCounters(record_id)
        gcm.bind_counters(counters)  # each task has its own context copy
        provider = _provider()
        for _ in range(n):
            await provider.get_widget(record_id)
        await provider.get_widget("someone-else")
        return counters

    a, b = await asyncio.gather(asyncio.create_task(job("A", 3)), asyncio.create_task(job("B", 5)))
    assert (a.calls, a.record_reads) == (4, 3)
    assert (b.calls, b.record_reads) == (6, 5)
    assert gcm.snapshot()["background"]["calls"] == 0


async def test_failing_call_records_an_error_class_and_propagates() -> None:  # T5
    async def boom() -> list:
        raise ValueError("secret text the sample must not keep")

    with pytest.raises(ValueError, match="secret text"):
        await _provider(boom).get_widget("w1")
    row = _by_name("Provider.get_widget")
    assert row["count"] == 1 and row["errors"] == 1
    assert "secret" not in json.dumps(gcm.snapshot())


async def test_listener_sees_error_class() -> None:  # T5
    seen: list[gcm.GraphCallSample] = []
    gcm.add_listener(seen.append)
    try:
        async def boom() -> list:
            raise KeyError("k")
        with pytest.raises(KeyError):
            await _provider(boom).get_widget("w1")
    finally:
        gcm.remove_listener(seen.append)
    assert [s.error for s in seen] == ["KeyError"]


async def test_off_records_nothing_and_behaves_the_same(monkeypatch: pytest.MonkeyPatch) -> None:  # T7
    monkeypatch.setenv("GRAPH_CALL_METRICS", "off")
    counters = gcm.RecordGraphCounters("r")
    token = gcm.bind_counters(counters)
    try:
        assert await _provider().get_widget("r") == [{"a": 1}, {"a": 2}]
    finally:
        gcm.unbind_counters(token)
    assert gcm.snapshot()["calls"] == 0 and counters.calls == 0 and counters.as_fields() == {}
    assert gcm.current_call() is None


async def test_samples_and_sink_carry_no_parameters_or_content(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # T9
    sink = _sink_file(tmp_path, monkeypatch)
    seen: list[gcm.GraphCallSample] = []
    gcm.add_listener(seen.append)
    try:
        await _provider().get_widget("SECRET-PARAM-VALUE")
    finally:
        gcm.remove_listener(seen.append)
    gcm.reset()  # closes the sink
    text = sink.read_text()
    assert "SECRET-PARAM-VALUE" not in text and "MATCH" not in text
    assert "SECRET-PARAM-VALUE" not in repr(seen) and "MATCH" not in repr(seen)
    line = json.loads(text.splitlines()[0])
    assert set(line) == {"ts", "backend", "statement", "wall_ms", "server_ms", "pool_ms", "loop_late_ms", "client_ms",
                         "rows", "error", "scope"}


async def test_sink_is_bounded_and_rotated(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    sink = _sink_file(tmp_path, monkeypatch)
    monkeypatch.setenv("GRAPH_CALL_METRICS_SINK_MAX_MB", "0.001")  # floored at 1 KiB
    provider = _provider()
    for _ in range(40):
        await provider.get_widget("w")
    gcm.reset()
    assert (tmp_path / f"calls.{os.getpid()}.jsonl.1").exists()
    assert not sink.exists() or sink.stat().st_size < 4096


async def test_index_end_carries_graph_totals(caplog: pytest.LogCaptureFixture) -> None:  # T2 (unit half)
    import logging

    logger = logging.getLogger("test_graph_call_index_end")
    logger.setLevel(logging.DEBUG)
    timeline, token = timing.begin_record("rec-9", "newRecord", "light")
    provider = _provider()
    for _ in range(3):
        await provider.get_widget("rec-9")
    await asyncio.create_task(provider.get_widget("rec-9"))  # a spawned task shares the record's counters
    with caplog.at_level(logging.DEBUG, logger="test_graph_call_index_end"):
        timing.end_record(timeline, token, outcome="ok", logger=logger)
    (end,) = [r for r in caplog.records if r.getMessage() == timing.INDEX_END]
    assert end.graph_calls == 4 and end.record_reads == 4
    assert end.graph_server_ms == 8.0 and end.graph_pool_ms == 4.0
    assert end.graph_ms >= 4.0
    # Closing the record unbinds it: later calls are background.
    await provider.get_widget("rec-9")
    assert gcm.snapshot()["background"]["calls"] == 1


async def test_percentiles_come_from_the_histogram() -> None:
    async def slow() -> list:
        await asyncio.sleep(0.02)
        return []

    p = _provider()
    for _ in range(9):
        await _provider(lambda: asyncio.sleep(0, [])).get_widget("x")
    await _provider(slow).get_widget("x")
    row = _by_name("Provider.get_widget")
    assert row["count"] == 10 and row["p50_ms"] < 5 and row["p99_ms"] >= 20
    assert p is not None


async def test_overhead_is_under_50_us_per_call(monkeypatch: pytest.MonkeyPatch) -> None:  # T6
    """CPU of the calling thread (collector paused), not the host's clock: a busy gate host moves a wall-clock reading, not this."""
    async def noop() -> list:
        return []

    provider = Provider(FakeGraphClient(noop))
    n = 10_000

    async def spent() -> float:
        with thread_cpu() as cpu:
            for _ in range(n):
                await provider.get_widget("w")
        return cpu.seconds

    await spent()  # the statement-name cache
    on = await spent()
    monkeypatch.setenv("GRAPH_CALL_METRICS", "off")
    off = await spent()
    assert (on - off) / n * 1e6 <= 50


@pytest.mark.parametrize("value", ["inf", "-5", "nan", "abc", "1e400", "0"])
async def test_odd_sink_sizes_fall_back_and_never_drop_samples(tmp_path, monkeypatch, value: str) -> None:  # QA-N0a-2
    _sink_file(tmp_path, monkeypatch)
    monkeypatch.setenv("GRAPH_CALL_METRICS_SINK_MAX_MB", value)
    seen: list[gcm.GraphCallSample] = []
    gcm.add_listener(seen.append)
    try:
        await _provider().get_widget("w")
    finally:
        gcm.remove_listener(seen.append)
    assert len(seen) == 1


def test_processes_sharing_a_sink_setting_write_files_of_their_own(tmp_path) -> None:  # QA-N0a-3
    script = textwrap.dedent(
        """
        import asyncio, sys
        sys.path.insert(0, sys.argv[1])
        from app.utils import graph_call_metrics as gcm
        async def main():
            for _ in range(300):
                with gcm.graph_call("fakedb", "op", name="x"):
                    await asyncio.sleep(0)
        asyncio.run(main())
        """
    )
    env = {**os.environ, "GRAPH_CALL_METRICS_SINK": str(tmp_path / "shared.jsonl"), "GRAPH_CALL_METRICS_SINK_MAX_MB": "0.001"}
    root = str(__import__("pathlib").Path(gcm.__file__).resolve().parents[2])
    procs = [subprocess.Popen([sys.executable, "-c", script, root], env=env) for _ in range(2)]
    assert [p.wait(timeout=60) for p in procs] == [0, 0]
    files = sorted(tmp_path.iterdir())
    pids = {f.name.split(".")[1] for f in files}
    assert len(pids) == 2, [f.name for f in files]
    for f in files:
        assert f.stat().st_size < 2 * 1024 + 512, (f.name, f.stat().st_size)  # bound 1 KiB, one line over
        for line in f.read_text().splitlines():
            json.loads(line)  # no interleaved partial lines
    assert not (tmp_path / "shared.jsonl").exists()


async def test_a_call_made_through_the_loop_bridge_is_named_after_its_caller() -> None:  # QA-N0a-5
    from app.utils.loop_bridge import run_on_loop

    owner = asyncio.new_event_loop()
    import threading

    thread = threading.Thread(target=owner.run_forever, daemon=True)
    thread.start()
    provider = _provider()
    try:
        await run_on_loop(owner, provider.client.run("RETURN 1", {}))
        (row,) = gcm.snapshot()["statements"]
    finally:
        owner.call_soon_threadsafe(owner.stop)
        thread.join(5)
        owner.close()
    assert row["statement"] != "run" and "test_graph_call_metrics" in row["statement"], row["statement"]


async def test_a_client_coroutine_run_as_its_own_task_is_marked_unattributed() -> None:  # QA-N0a-7
    """No caller frame survives ``gather(client.run(...))``: the bucket says so, instead of passing for a statement."""
    client = FakeGraphClient(_ok)
    await asyncio.gather(client.run("RETURN 1", {}), client.run("RETURN 2", {}))
    (row,) = gcm.snapshot()["statements"]
    assert row["statement"] == "unattributed.run" and row["count"] == 2
