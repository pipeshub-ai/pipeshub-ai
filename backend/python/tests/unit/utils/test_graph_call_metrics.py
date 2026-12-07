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
    assert row["count"] == 1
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
    gcm.flush()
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


async def test_the_measured_path_adds_a_bounded_number_of_calls_per_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic, whatever the host: the Python and C calls one statement makes with the metrics on against off. A host-clock budget on a
    shared runner measures the runner; the count does not move with load, and a loop or a second pass added to the path moves it at once
    (39 calls today, against 21 for the statement itself)."""
    async def noop() -> list:
        return []

    provider = Provider(FakeGraphClient(noop))

    async def calls_per_statement() -> float:
        seen = 0

        def profile(_frame: object, event: str, _arg: object) -> None:
            nonlocal seen
            if event in ("call", "c_call"):
                seen += 1
        await provider.get_widget("w")                                  # the statement-name cache
        sys.setprofile(profile)
        try:
            for _ in range(10):
                await provider.get_widget("w")
        finally:
            sys.setprofile(None)
        return seen / 10

    monkeypatch.delenv("GRAPH_CALL_METRICS", raising=False)
    on = await calls_per_statement()
    monkeypatch.setenv("GRAPH_CALL_METRICS", "off")
    off = await calls_per_statement()
    assert on - off <= 45, f"{on - off:.0f} extra calls per statement (on {on:.0f}, off {off:.0f})"
    assert on > off, "the metrics path was not measured"


async def test_the_measured_path_takes_no_lock_and_does_no_io_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic, whatever the host: with the sink off, one measured call takes the registry lock once (to add its figures, as the
    health snapshot reads them) and never the sink's, starts no thread and opens no file."""
    import builtins
    import threading

    async def noop() -> list:
        return []

    provider = Provider(FakeGraphClient(noop))
    await provider.get_widget("w")      # the statement-name cache
    taken: list[str] = []

    class Counting:
        def __init__(self, name: str, inner: object) -> None:
            self.name, self.inner = name, inner

        def __enter__(self) -> object:
            taken.append(self.name)
            return self.inner.__enter__()  # type: ignore[attr-defined]

        def __exit__(self, *exc: object) -> object:
            return self.inner.__exit__(*exc)  # type: ignore[attr-defined]

    reg = gcm._REGISTRY
    monkeypatch.setattr(reg, "_lock", Counting("registry", reg._lock))
    monkeypatch.setattr(reg, "_sink_lock", Counting("sink", reg._sink_lock))
    monkeypatch.setattr(reg, "_sink_start_lock", Counting("start", reg._sink_start_lock))
    opened: list[object] = []
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda *a, **k: (opened.append(a), real_open(*a, **k))[1])
    threads = threading.active_count()

    await provider.get_widget("w")

    assert taken == ["registry"] and not opened and threading.active_count() == threads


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


async def test_a_write_that_names_the_record_is_no_read_of_it_on_any_backend() -> None:
    """A client says before the call that it writes (PostgreSQL, ArangoDB); the Neo4j client says so from the reply."""
    counters = gcm.RecordGraphCounters("rec-w")
    token = gcm.bind_counters(counters)
    try:
        for writes in (True, None):
            with gcm.graph_call("postgres", "execute", name="t", values=("rec-w",), writes=writes) as call:
                call.set_rows([])
    finally:
        gcm.unbind_counters(token)
    assert counters.calls == 2 and counters.record_reads == 1


def test_postgres_statements_are_classified_by_kind_and_by_dml() -> None:
    from app.core.db.uow import _writes

    assert _writes("execute", "SELECT 1") is True
    assert _writes("executemany", "x") is True
    assert _writes("fetchrow", "INSERT INTO t (a) VALUES ($1) RETURNING a") is True
    assert _writes("fetch", 'UPDATE "t" SET a = 1 WHERE id = $1 RETURNING id') is True
    assert _writes("fetch", "SELECT * FROM t WHERE note = 'update x set'") is None
    assert _writes("fetchval", "/* delete from t */ SELECT count(*) FROM t") is None
    for lock in ("FOR UPDATE", "FOR UPDATE SKIP LOCKED", "FOR NO KEY UPDATE OF n", "for  update nowait"):
        assert _writes("fetch", f"SELECT * FROM graph.nodes WHERE id = $1 {lock}") is None      # a locking read is a read
    assert _writes("fetch", "WITH u AS (UPDATE graph.nodes SET a = 1 WHERE id = $1 RETURNING id) SELECT * FROM u") is True


def test_every_arango_write_operation_declares_it() -> None:
    from app.services.graph_db.arango import arango_http_client as client

    assert {"create_document", "update_document", "delete_document", "batch_insert_documents", "batch_upsert_documents",
            "batch_delete_documents", "create_edge"} == set(client._WRITE_OPS)


def test_a_graph_call_waits_for_no_sink_write_and_neither_does_the_health_snapshot(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The call is made on the event loop: the file is written by a thread of its own."""
    import threading

    _sink_file(tmp_path, monkeypatch)
    in_write, release = threading.Event(), threading.Event()

    def slow_write(self: object, sample: object) -> None:
        in_write.set()
        release.wait(10)

    monkeypatch.setattr(gcm._Registry, "_write_sink", slow_write)
    sample = gcm.GraphCallSample(
        backend="b", statement="s", wall_ms=1.0, server_ms=None, pool_ms=None, loop_late_ms=0.0, client_ms=1.0, rows=1,
        error=None, writes=None, counters=None, scope="background",
    )
    try:
        gcm._REGISTRY.record(sample)
        assert in_write.wait(5)          # the writer is inside a file write now: a call made meanwhile must still return
        done = threading.Event()
        threading.Thread(target=lambda: (gcm._REGISTRY.record(sample), gcm.snapshot(), done.set())).start()
        assert done.wait(2), "a call or the snapshot waited for the sink write"
    finally:
        release.set()
        gcm.flush()



async def test_the_overhead_benchmark_stops_when_the_seed_or_a_timed_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run whose operations failed must not pass its budget on the timings of the failures."""
    import argparse
    from unittest.mock import AsyncMock, MagicMock

    from tests.perf import bench_graph_call_metrics_overhead as bench

    args = argparse.Namespace(store="arango", attempts=1, pairs=1, max_relative=1.0, max_absolute_us=1.0, history="")

    def provider(seed: object, document: object) -> MagicMock:
        p = MagicMock()
        p.batch_upsert_nodes = AsyncMock(return_value=seed)
        p.get_document = AsyncMock(return_value=document)
        p.disconnect = AsyncMock()
        return p

    for seed, document, message in ((False, {"_key": "k"}, "cannot seed"), (True, None, "not there after the seed")):
        monkeypatch.setattr(bench, "connect", AsyncMock(return_value=provider(seed, document)))
        with pytest.raises(SystemExit, match=message):
            await bench.main(args)

    seeded = provider(None, {"_key": "k"})  # the Neo4j write answers None on success: the run goes on, and its reads raise on failure
    monkeypatch.setattr(bench, "connect", AsyncMock(return_value=seeded))

    async def one_pair(read, key: str, pairs: int) -> list[tuple[float, float]]:
        await read()
        return [(1.0, 1.0)]

    monkeypatch.setattr(bench, "measure_overhead", one_pair)
    await bench.main(args)
    assert seeded.get_document.await_args.kwargs == {"raise_on_error": True}


def test_only_statements_on_the_graph_schema_are_graph_calls() -> None:
    """The unit of work also carries the broker, the KV store and pgvector: they are no graph calls."""
    from app.core.db.uow import _on_graph

    assert _on_graph("SELECT * FROM graph.nodes WHERE id = $1")
    assert _on_graph('INSERT INTO "graph"."edges" (a) VALUES ($1)')
    assert _on_graph("SELECT graph.get_neighbors_for_nodes_by_relationship_types($1)")
    assert not _on_graph("SELECT * FROM kv_store WHERE key = $1")
    assert not _on_graph("INSERT INTO queue_messages (a) VALUES ($1)")
    assert not _on_graph("SELECT 1 /* graph.nodes */ -- graph.edges")
    assert not _on_graph("SELECT 'graph.nodes'")


def test_a_neo4j_write_that_changes_nothing_is_still_a_write() -> None:
    """An idempotent MERGE on an existing node, or a DELETE that matches nothing, is not a read of the record it names."""
    from types import SimpleNamespace

    from app.services.graph_db.neo4j.neo4j_client import _note_summary

    class Call:
        def note_server(self, *a: object) -> None: ...
        def note_updates(self, *, writes: bool | None, counters: object = None) -> None:
            self.writes, self.counters = writes, counters

    idle = SimpleNamespace(contains_updates=False)
    for query_type, expected in (("w", True), ("rw", True), ("r", False), (None, False)):
        call = Call()
        _note_summary(call, SimpleNamespace(query_type=query_type, counters=idle), 1.0)
        assert call.writes is expected and call.counters is None
    changed = Call()
    _note_summary(changed, SimpleNamespace(query_type="w", counters=SimpleNamespace(contains_updates=True, nodes_created=2)), 1.0)
    assert changed.writes is True and changed.counters == {"nodes_created": 2}


async def test_a_cursor_of_several_pages_reports_the_query_time_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """ArangoDB's ``executionTime`` is the query's, not the page's: a reply repeats it or carries it on the last page only."""
    import logging
    from unittest.mock import AsyncMock, MagicMock

    from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient

    def reply(status: int, body: dict) -> MagicMock:
        resp = MagicMock(status=status)
        resp.json = AsyncMock(return_value=body)
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=resp)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    stats = {"extra": {"stats": {"executionTime": 0.25}}}
    session = MagicMock()
    session.post.return_value = reply(201, {"result": [1], "hasMore": True, "id": "c1", **stats})
    session.put.side_effect = [reply(200, {"result": [2], "hasMore": True, "id": "c1", **stats}),
                               reply(200, {"result": [3], "hasMore": False, **stats})]
    client = ArangoHTTPClient("http://localhost:8529", "root", "pw", "db", logging.getLogger("test.cursor"))
    client._get_session = AsyncMock(return_value=session)

    assert await client.execute_aql("FOR d IN c RETURN d", batch_size=1) == [1, 2, 3]      # measured by the client's own decorator
    (row,) = [r for r in gcm.snapshot()["statements"] if r["backend"] == "arango"]
    assert row["server_ms"] == pytest.approx(250.0)           # once, not three times


async def test_a_cursor_whose_later_page_fails_keeps_the_time_it_was_told() -> None:
    import logging
    from unittest.mock import AsyncMock, MagicMock

    from app.services.graph_db.arango.arango_http_client import (
        ArangoHTTPClient,
        ArangoQueryError,
    )

    def reply(status: int, body: dict) -> MagicMock:
        resp = MagicMock(status=status)
        resp.json = AsyncMock(return_value=body)
        resp.text = AsyncMock(return_value="unavailable")
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=resp)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    session = MagicMock()
    session.post.return_value = reply(201, {"result": [1], "hasMore": True, "id": "c1", "extra": {"stats": {"executionTime": 0.25}}})
    session.put.return_value = reply(503, {})
    client = ArangoHTTPClient("http://localhost:8529", "root", "pw", "db", logging.getLogger("test.cursor"))
    client._get_session = AsyncMock(return_value=session)

    with pytest.raises(ArangoQueryError):
        await client.execute_aql("FOR d IN c RETURN d", batch_size=1)
    (row,) = [r for r in gcm.snapshot()["statements"] if r["backend"] == "arango"]
    assert row["server_ms"] == pytest.approx(250.0)


async def test_a_sample_keeps_its_fields_and_cannot_be_changed() -> None:
    """The figures every reader (the health snapshot, the sink, listeners, ``index.end``) takes from a sample, under the same names."""
    seen: list[gcm.GraphCallSample] = []
    gcm.add_listener(seen.append)
    try:
        await _provider().get_widget("w1")
    finally:
        gcm.remove_listener(seen.append)
    (sample,) = seen
    assert gcm.GraphCallSample._fields == (
        "backend", "statement", "wall_ms", "server_ms", "pool_ms", "loop_late_ms", "client_ms", "rows", "error", "writes", "counters",
        "scope",
    )
    assert (sample.backend, sample.rows, sample.server_ms, sample.pool_ms, sample.error, sample.scope) == ("fakedb", 2, 2.0, 1.0, None,
                                                                                                         "background")
    assert sample.statement.endswith("Provider.get_widget") and sample.wall_ms >= sample.client_ms >= 0.0
    with pytest.raises(AttributeError):
        sample.rows = 3  # type: ignore[misc]


async def test_the_measured_path_leaves_no_cyclic_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the metrics make per call is freed by reference counting. Garbage in a cycle waits for a collection, and a full one rescans the
    whole heap: on the overhead benchmark (#7408) those pauses, not the metrics' own work, decided which blocks were slow."""
    import gc

    provider = _provider()
    counters = gcm.RecordGraphCounters("w1")
    token = gcm.bind_counters(counters)

    async def garbage_per_call(n: int = 50) -> int:
        await provider.get_widget("w1")
        gc.collect()
        gc.set_debug(gc.DEBUG_SAVEALL)
        try:
            for _ in range(n):
                await provider.get_widget("w1")
            gc.collect()
            return len(gc.garbage)
        finally:
            gc.set_debug(0)
            gc.garbage.clear()

    try:
        monkeypatch.setenv("GRAPH_CALL_METRICS", "off")
        off = await garbage_per_call()
        monkeypatch.delenv("GRAPH_CALL_METRICS")
        on = await garbage_per_call()
    finally:
        gcm.unbind_counters(token)
    assert counters.calls > 50, "the metrics path was not measured"
    assert on <= off, f"the metrics left {on - off} objects in cycles over 50 calls"


async def test_the_measured_path_does_no_work_per_row() -> None:
    """A call's cost does not grow with its result: the row count is the list's length, the rows are never walked."""
    class Rows(list):
        def __iter__(self):  # noqa: ANN204
            raise AssertionError("the metrics walked the rows")

        def __getitem__(self, index: object) -> object:
            raise AssertionError("the metrics read a row")

    async def many() -> list:
        return Rows([{"n": i} for i in range(10_000)])

    result = await _provider(many).get_widget("w1")
    assert len(result) == 10_000 and _by_name("Provider.get_widget")["rows"] == 10_000


async def test_calls_started_in_one_pass_of_the_loop_share_one_lateness_probe() -> None:
    """One zero-delay callback per pass of the loop, not one per call: each call still gets how far behind the loop was when it
    began, measured from its own start, so work the loop did between two calls of the pass is not counted in the later one."""
    import time

    loop = asyncio.get_running_loop()
    scheduled: list[object] = []
    real_call_soon = loop.call_soon

    def counting_call_soon(callback: object, *args: object, **kwargs: object) -> object:
        if callback is gcm._probe:
            scheduled.append(kwargs.get("context"))
        return real_call_soon(callback, *args, **kwargs)

    loop.call_soon = counting_call_soon  # type: ignore[method-assign]
    try:
        first = gcm.graph_call("fakedb", "run")
        time.sleep(0.03)  # work between the two calls, in the same pass
        second = gcm.graph_call("fakedb", "run")
        with first, second:
            time.sleep(0.02)  # the loop is held: the probe runs late for both
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        third = gcm.graph_call("fakedb", "run")  # a later pass: a probe of its own
        with third:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
    finally:
        del loop.call_soon
    assert len(scheduled) == 2 and loop not in gcm._PROBES
    assert first._late_ms >= 50.0 and 20.0 <= second._late_ms < first._late_ms - 25.0
    assert scheduled[0] is not scheduled[1], "two probes ran in one Context: a Context cannot be entered twice at once"
    assert gcm.snapshot()["calls"] == 3


def test_probes_on_loops_in_other_threads_run_while_one_is_running() -> None:
    """A probe runs while another loop's probe is still running, on another thread. With one Context shared by every probe, the second
    could not enter it: the callback was dropped and its loop's batch stayed behind for good, every later call there reading 0 ms."""
    import threading

    inside, release = threading.Event(), threading.Event()
    real_probe = gcm._probe

    def slow_probe(loop: asyncio.AbstractEventLoop, *args: object) -> None:
        if threading.current_thread() is not threading.main_thread():
            inside.set()
            release.wait(5)
        real_probe(loop, *args)

    late: dict[str, float] = {}

    def run_one(name: str) -> None:
        async def one() -> None:
            with gcm.graph_call("fakedb", "run") as call:
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            late[name] = call._late_ms
            late[name + "_stale"] = float(asyncio.get_running_loop() in gcm._PROBES)
        asyncio.run(one())

    gcm._probe = slow_probe
    other = threading.Thread(target=run_one, args=("other",))
    try:
        other.start()
        assert inside.wait(5)
        run_one("main")  # runs while the other thread's probe is still inside its callback
    finally:
        release.set()
        other.join(5)
        gcm._probe = real_probe
    assert not other.is_alive(), "the other thread's loop did not finish"
    assert late["main_stale"] == 0.0 and late["other_stale"] == 0.0
    assert gcm.snapshot()["calls"] == 2
