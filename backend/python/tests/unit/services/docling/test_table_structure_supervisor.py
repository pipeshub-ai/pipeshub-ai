"""The supervisor of the table-structure child: a real child process with a stand-in model."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import threading
import time

import cv2
import numpy as np
import pytest

from app.services.docling import table_structure as ts
from tests.support.eventually import until
from tests.support.log_capture import failure_line
from tests.support.settle import settle

FACTORY = "tests.unit.services.docling.fake_table_model:build"
PNG = cv2.imencode(".png", np.zeros((8, 6, 3), np.uint8))[1].tobytes()


def spec(tid: str = "a", cap: int = 50, tokens: int = 2) -> dict:
    return {
        "id": tid, "scale_factor": 1.0, "page_w": 100.0, "page_h": 100.0, "table_bbox": [0, 0, 8, 6], "cap": cap,
        "tokens": [{"id": k, "bbox": [0, 0, 1, 1], "text": "x"} for k in range(tokens)],
    }


def supervisor(**kw) -> ts.TableSupervisor:
    kw.setdefault("memory_available", lambda: 10**12)
    kw.setdefault("weights_dir", lambda _mode: "unused")
    kw.setdefault("factory", FACTORY)
    kw.setdefault("kill_grace_s", 2.0)
    kw.setdefault("start_timeout_s", 60.0)
    return ts.TableSupervisor(**kw)


def alive(pid: int | None) -> bool:
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_a_table_is_answered_and_the_model_block_is_built() -> None:
    s = supervisor()
    try:
        r = await s.run_table(spec(), PNG)
        assert r["status"] == "ok" and len(r["cells"]) == 2 and r["shape"] == [8, 6, 3]
        info = s.model_info
        assert info is not None and info.docling_ibm_models == "0.0-fake" and len(info.config_sha256) == 64
    finally:
        await s.shutdown()


async def test_the_timeout_kills_only_that_table_and_the_child_is_replaced() -> None:
    s = supervisor(model_timeout_ceiling=1.0)
    try:
        first = await s.run_table(spec("a"), PNG)
        pid1 = s.child_pid
        slow = await s.run_table(spec("sleep-30"), PNG)
        assert slow == {"status": "error", "err": "timeout"}
        assert s.stats["kills"] == 1 and s.stats["timeouts"] == 1
        assert not alive(pid1)
        after = await s.run_table(spec("b"), PNG)
        assert first["status"] == "ok" and after["status"] == "ok" and s.stats["respawns"] == 1
        assert after["pid"] != first["pid"]
    finally:
        await s.shutdown()


async def test_a_model_exception_fails_one_table_and_the_child_lives_on() -> None:
    s = supervisor()
    try:
        boom = await s.run_table(spec("boom"), PNG)
        ok = await s.run_table(spec("a"), PNG)
        assert boom == {"status": "error", "err": "RuntimeError"} and ok["status"] == "ok"
        assert s.stats["kills"] == 0
    finally:
        await s.shutdown()


async def test_a_child_that_dies_is_reported_and_replaced() -> None:
    s = supervisor()
    try:
        r = await s.run_table(spec("die"), PNG)
        assert r == {"status": "error", "err": "child_exit"}
        again = await s.run_table(spec("a"), PNG)
        assert again["status"] == "ok" and s.stats["respawns"] == 1
    finally:
        await s.shutdown()


async def test_a_library_that_prints_on_stdout_does_not_corrupt_the_answers() -> None:
    s = supervisor()
    try:
        assert (await s.run_table(spec("print"), PNG))["status"] == "ok"
        assert (await s.run_table(spec("after"), PNG))["status"] == "ok"
    finally:
        await s.shutdown()


async def test_the_child_runs_with_one_thread_unless_told_otherwise() -> None:
    assert ts.DEFAULT_THREADS == 1
    s = supervisor()
    try:
        assert (await s.run_table(spec("a"), PNG))["threads"] == 1
    finally:
        await s.shutdown()


async def test_a_cap_hit_is_counted() -> None:
    s = supervisor()
    try:
        r = await s.run_table(spec("cap"), PNG)
        assert r["status"] == "cap_hit" and s.stats["cap_hits"] == 1
    finally:
        await s.shutdown()


async def test_the_child_exits_when_idle_and_the_next_table_starts_a_new_one() -> None:
    s = supervisor(idle_seconds=1.0)
    try:
        await s.run_table(spec("a"), PNG)
        pid = s.child_pid
        for _ in range(60):
            if not alive(pid):
                break
            await asyncio.sleep(0.1)
        assert not alive(pid)
        r = await s.run_table(spec("b"), PNG)
        assert r["status"] == "ok" and r["pid"] != pid
    finally:
        await s.shutdown()


async def test_shutdown_leaves_no_child() -> None:
    s = supervisor()
    await s.run_table(spec("a"), PNG)
    pid = s.child_pid
    await s.shutdown()
    for _ in range(30):
        if not alive(pid):
            break
        await asyncio.sleep(0.1)
    assert not alive(pid)


async def test_too_little_memory_is_an_error_not_a_start(tmp_path, monkeypatch) -> None:
    marker = tmp_path / "loads"
    monkeypatch.setenv("PIPESHUB_TABLE_FAKE_MARKER", str(marker))
    s = supervisor(memory_available=lambda: 1024)
    r = await s.run_table(spec("a"), PNG)
    assert r == {"status": "error", "err": "memory"}
    assert not marker.exists()
    s2 = supervisor(memory_available=lambda: None)
    assert (await s2.run_table(spec("a"), PNG))["err"] == "memory"


async def test_missing_weights_are_an_error() -> None:
    def no_weights(_mode: str) -> str:
        raise FileNotFoundError("nowhere")

    s = supervisor(weights_dir=no_weights)
    assert (await s.run_table(spec("a"), PNG)) == {"status": "error", "err": "weights"}


async def test_the_child_loads_the_model_once_for_many_tables(tmp_path, monkeypatch) -> None:
    marker = tmp_path / "loads"
    monkeypatch.setenv("PIPESHUB_TABLE_FAKE_MARKER", str(marker))
    s = supervisor()
    try:
        for i in range(3):
            assert (await s.run_table(spec(f"t{i}"), PNG))["status"] == "ok"
        assert len(marker.read_text().split()) == 1
    finally:
        await s.shutdown()


async def test_the_child_does_not_see_the_services_secrets_or_import_the_service(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SOME_SERVICE_SECRET", "hunter2")
    env = ts._child_env()
    assert "SOME_SERVICE_SECRET" not in env and "PATH" in env
    import subprocess

    code = "import sys, app.services.docling.table_structure_child as c; print(sorted(m for m in sys.modules if m.startswith(('app.services.docling', 'app.docling_main', 'fastapi'))))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "docling_service" not in out.stdout and "fastapi" not in out.stdout and "docling_main" not in out.stdout


def test_the_per_table_timeout_formula() -> None:
    assert ts.table_timeout_s(50, 120) == 10.0  # floor
    assert ts.table_timeout_s(1000, 120) == 60.0
    assert ts.table_timeout_s(1000, 20) == 20.0  # ceiling


async def test_a_child_that_ignores_terminate_is_killed_after_the_grace_period(monkeypatch) -> None:
    monkeypatch.setenv("PIPESHUB_TABLE_FAKE_IGNORE_TERM", "1")
    s = supervisor(model_timeout_ceiling=1.0, kill_grace_s=0.5)
    try:
        await s.run_table(spec("a"), PNG)
        pid = s.child_pid
        # A hang guard: without the kill after the grace, the wait outlasts the 30 s sleep.
        result = await settle(s.run_table(spec("sleep-30"), PNG))
        assert result == {"status": "error", "err": "timeout"}
        assert not alive(pid)  # SIGTERM is ignored: only the kill after the grace ends it
    finally:
        monkeypatch.delenv("PIPESHUB_TABLE_FAKE_IGNORE_TERM")
        await s.shutdown()


async def test_after_a_cancelled_table_the_next_answer_is_its_own(tmp_path, monkeypatch) -> None:
    received = tmp_path / "received"
    monkeypatch.setenv("PIPESHUB_TABLE_FAKE_RECEIVED", str(received))
    s = supervisor()
    try:
        await s.run_table(spec("a"), PNG)
        pid = s.child_pid
        task = asyncio.create_task(s.run_table(spec("sleep-3", tokens=7), PNG))
        assert await until(received.exists)  # the child holds the table and owes its answer
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not alive(pid)  # the child that owes an answer is gone
        nxt = await s.run_table(spec("b", tokens=3), PNG)
        assert nxt["status"] == "ok" and len(nxt["cells"]) == 3  # its own answer, not the cancelled table's 7 cells
        third = await s.run_table(spec("c", tokens=2), PNG)
        assert len(third["cells"]) == 2
    finally:
        await s.shutdown()


async def test_an_answer_for_another_request_is_discarded_and_the_child_replaced(monkeypatch) -> None:
    s = supervisor()
    try:
        await s.run_table(spec("a"), PNG)
        real = ts._aread_frame

        async def wrong_id(reader) -> tuple | None:
            frame = await real(reader)
            return None if frame is None else ({**frame[0], "id": 999}, frame[1])

        monkeypatch.setattr(ts, "_aread_frame", wrong_id)
        assert await s.run_table(spec("b"), PNG) == {"status": "error", "err": "child_desync"}
        assert s.stats["desyncs"] == 1 and s.stats["kills"] == 1
        monkeypatch.undo()
        assert (await s.run_table(spec("c"), PNG))["status"] == "ok"
    finally:
        await s.shutdown()


@pytest.fixture
def own_supervisor(monkeypatch) -> None:
    """The process's supervisor slot, restored after the test whatever it asserts."""
    monkeypatch.setitem(ts._holder, "s", None)


@pytest.mark.parametrize("value", ["0", "-5", "nan", "inf", "-inf", "abc"])
@pytest.mark.usefixtures("own_supervisor")
def test_a_bad_model_timeout_is_ignored_with_a_warning_by_the_service_and_the_client(monkeypatch, caplog, value) -> None:
    import logging

    from app.modules.parsers.pdf import table_hybrid_flow as flow
    from app.services.docling import table_structure_schema as sch

    monkeypatch.setenv("PDF_TABLE_MODEL_TIMEOUT_S", value)
    caplog.set_level(logging.WARNING)
    assert ts.get_supervisor().model_timeout_ceiling == 120.0 and flow.model_timeout_s() == 120.0 == sch.model_timeout_s()
    assert "PDF_TABLE_MODEL_TIMEOUT_S" in caplog.text


@pytest.mark.usefixtures("own_supervisor")
def test_a_good_model_timeout_is_the_same_in_the_service_and_the_client(monkeypatch) -> None:
    from app.modules.parsers.pdf import table_hybrid_flow as flow

    monkeypatch.setenv("PDF_TABLE_MODEL_TIMEOUT_S", "45.5")
    assert ts.get_supervisor().model_timeout_ceiling == 45.5 == flow.model_timeout_s()


def test_an_image_whose_header_is_too_large_is_refused_before_it_is_decoded(monkeypatch) -> None:
    import struct
    import zlib

    from app.services.docling import table_structure_child as child

    def png_header(w: int, h: int) -> bytes:
        ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))

    def no_decode(*_a, **_k) -> None:
        raise AssertionError("decoded")

    monkeypatch.setattr(cv2, "imdecode", no_decode)
    for blob in (png_header(32000, 32000), png_header(16000, 16000), b"GIF89a" + b"\0" * 40):
        with pytest.raises(ValueError, match="bad image"):
            child._decode_png(blob)
    monkeypatch.undo()
    small = cv2.imencode(".png", np.zeros((8, 6, 3), np.uint8))[1].tobytes()
    assert child._decode_png(small).shape == (8, 6, 3)


async def test_a_child_that_stops_reading_its_input_times_out_and_is_killed() -> None:
    s = supervisor(model_timeout_ceiling=1.0)
    stuck = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(60)", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    s._proc = stuck
    try:
        big = b"\0" * (4 * 1024 * 1024)  # far more than a pipe holds: the write cannot drain
        r = await asyncio.wait_for(s.run_unlocked(spec("a"), big), 20)
        assert r == {"status": "error", "err": "timeout"}
        assert not alive(stuck.pid) or stuck.returncode is not None
    finally:
        if stuck.returncode is None:
            stuck.kill()
            await stuck.wait()
        await s.shutdown()


async def test_the_model_starts_before_the_permit_is_taken_and_within_the_callers_deadline() -> None:
    import contextlib

    downloaded = threading.Event()

    def slow_weights(_mode: str) -> str:
        time.sleep(3.0)  # a slow download of the weights
        downloaded.set()
        return "unused"

    s = supervisor(weights_dir=slow_weights)
    permits: list[float] = []

    @contextlib.asynccontextmanager
    async def acquire(wait_s: float, threads: int):  # noqa: ANN202
        permits.append(wait_s)
        yield threads

    meta = ts.TableRequestMeta.model_validate({"v": 1, "tables": [
        {"id": "p1:b0", "image": "c0", "scale_factor": 1.0, "page_w": 100.0, "page_h": 100.0, "table_bbox": [0, 0, 8, 6], "cap": 10,
         "tokens": [{"id": 0, "bbox": [0, 0, 1, 1], "text": "x"}]},
    ]})
    try:
        results, refused = await ts.run_tables(meta, {"c0": PNG}, s, acquire, deadline=time.monotonic() + 1.0)
        assert (results, refused) == ([], "deadline")
        assert permits == []  # no permit is held while the model starts
        assert not downloaded.is_set()  # the caller's deadline ended the wait, not the end of the download
    finally:
        await s.shutdown()


async def test_a_host_that_refuses_the_child_process_fails_the_table_not_the_request(monkeypatch) -> None:
    async def refuse(*_a, **_k):  # noqa: ANN202
        raise BlockingIOError(11, "Resource temporarily unavailable")  # fork() at the process limit

    monkeypatch.setattr(ts.asyncio, "create_subprocess_exec", refuse)
    s = supervisor()
    meta = ts.TableRequestMeta.model_validate({"v": 1, "tables": [
        {"id": f"t{i}", "image": "c0", "scale_factor": 1.0, "page_w": 100.0, "page_h": 100.0, "table_bbox": [0, 0, 8, 6], "cap": 10,
         "tokens": []} for i in range(2)
    ]})
    results, refused = await ts.run_tables(meta, {"c0": PNG}, s, ts.no_gate, deadline=time.monotonic() + 60.0)
    assert refused is None and [(r.status, r.err) for r in results] == [("error", "spawn"), ("error", "spawn")]
    assert await s.run_table(spec(), PNG) == {"status": "error", "err": "spawn"}


async def test_a_start_cancelled_before_the_ready_frame_leaves_no_child_behind(monkeypatch, tmp_path) -> None:
    marker = tmp_path / "pids"
    monkeypatch.setenv("PIPESHUB_TABLE_FAKE_MARKER", str(marker))
    monkeypatch.setenv("PIPESHUB_TABLE_FAKE_LOAD_SECONDS", "3")
    s = supervisor()
    try:
        task = asyncio.ensure_future(s.run_table(spec("a"), PNG))
        assert await until(lambda: marker.exists() and bool(marker.read_text().strip()), 20.0)
        pid = int(marker.read_text().split()[0])
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert s.child_pid is None and not alive(pid)
        monkeypatch.delenv("PIPESHUB_TABLE_FAKE_LOAD_SECONDS")
        after = await s.run_table(spec("b"), PNG)
        assert after["status"] == "ok" and after["pid"] != pid
    finally:
        await s.shutdown()


async def test_a_ready_frame_without_the_model_block_is_a_failed_start_and_the_child_is_reaped(monkeypatch, tmp_path) -> None:
    marker = tmp_path / "pids"
    monkeypatch.setenv("PIPESHUB_TABLE_FAKE_MARKER", str(marker))
    monkeypatch.setenv("PIPESHUB_TABLE_FAKE_BAD_INFO", "1")
    s = supervisor()
    try:
        assert await s.run_table(spec(), PNG) == {"status": "error", "err": "start"}
        assert s.child_pid is None and s.model_info is None
        assert not alive(int(marker.read_text().split()[0]))
    finally:
        await s.shutdown()


async def test_a_child_flooding_a_reply_over_the_frame_limit_is_reaped(monkeypatch) -> None:
    monkeypatch.setenv("PIPESHUB_TABLE_FAKE_IGNORE_TERM", "1")  # only the kill ends it, as in the worst case
    s = supervisor(kill_grace_s=0.5)
    try:
        await s.run_table(spec("a"), PNG)
        pid = s.child_pid
        # A hang guard: without draining the pipe, the wait for the killed child never returns.
        result = await settle(s.run_table(spec("flood"), PNG))
        assert result == {"status": "error", "err": "child_exit"} and not alive(pid)
        monkeypatch.delenv("PIPESHUB_TABLE_FAKE_IGNORE_TERM")
        assert (await s.run_table(spec("b"), PNG))["status"] == "ok"
    finally:
        await s.shutdown()


@pytest.mark.parametrize("header", [b"{not json", b"[1, 2]"])
async def test_a_reply_header_that_is_not_a_json_object_is_a_protocol_failure(header: bytes) -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(ts.wire._FRAME.pack(len(header), 0) + header)
    reader.feed_eof()
    with pytest.raises(ts._BadFrame):
        await ts._aread_frame(reader)


async def test_a_malformed_reply_discards_the_child(monkeypatch) -> None:
    s = supervisor()
    try:
        await s.run_table(spec("a"), PNG)
        pid = s.child_pid

        async def bad(*_a, **_k):  # noqa: ANN202
            raise ts._BadFrame

        monkeypatch.setattr(s, "_exchange", bad)
        assert await s.run_table(spec("b"), PNG) == {"status": "error", "err": "child_protocol"}
        assert s.child_pid is None and not alive(pid)
    finally:
        await s.shutdown()


SECRET_PATH = "/srv/models/Quarterly-salaries"


async def test_a_weights_failure_is_one_text_free_line(caplog) -> None:
    def broken(_mode: str) -> str:
        raise RuntimeError(f"cannot open {SECRET_PATH}")

    s = supervisor(weights_dir=broken)
    with caplog.at_level(logging.WARNING, logger=ts.logger.name):
        assert await s.run_table(spec(), PNG) == {"status": "error", "err": "weights"}
    failure_line(caplog.records, "table_structure.weights_unavailable", "internal", logging.WARNING, SECRET_PATH)


async def test_a_spawn_failure_is_one_text_free_line(monkeypatch, caplog) -> None:
    async def refuse(*_a, **_k):  # noqa: ANN202
        raise BlockingIOError(11, f"cannot fork for {SECRET_PATH}")

    monkeypatch.setattr(ts.asyncio, "create_subprocess_exec", refuse)
    s = supervisor()
    with caplog.at_level(logging.WARNING, logger=ts.logger.name):
        assert await s.run_table(spec(), PNG) == {"status": "error", "err": "spawn"}
    failure_line(caplog.records, "table_structure.spawn_failed", "internal", logging.WARNING, SECRET_PATH)


async def test_a_table_that_raises_in_the_service_is_one_text_free_line(monkeypatch, caplog) -> None:
    s = supervisor()

    async def ready(_timeout_s: float) -> None:
        return None

    async def boom(_spec: dict, _png: bytes, **_kw: object) -> dict:
        raise RuntimeError("Item1 secret cell text")

    monkeypatch.setattr(s, "prepare", ready)
    monkeypatch.setattr(s, "run_unlocked", boom)
    meta = ts.TableRequestMeta.model_validate({"v": 1, "tables": [
        {"id": "t0", "image": "c0", "scale_factor": 1.0, "page_w": 100.0, "page_h": 100.0, "table_bbox": [0, 0, 8, 6], "cap": 10,
         "tokens": []},
    ]})
    with caplog.at_level(logging.WARNING, logger=ts.logger.name):
        results, refused = await ts.run_tables(meta, {"c0": PNG}, s, ts.no_gate, deadline=time.monotonic() + 60.0)
    assert refused is None and [(r.status, r.err) for r in results] == [("error", "service_exception")]
    failure_line(caplog.records, "table_structure.table_failed", "internal", logging.WARNING, "secret cell text")


def test_a_child_that_fails_reports_its_type_only(tmp_path) -> None:
    import subprocess

    env = {**os.environ, "PIPESHUB_TABLE_FAKE_LOAD_ERROR": "Item1 secret cell text"}
    weights = str(tmp_path / "Quarterly-salaries")
    out = subprocess.run(
        [sys.executable, "-m", ts.CHILD_MODULE, "--weights-dir", weights, "--factory", FACTORY],
        stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=60, check=False,
    )
    err = out.stderr.decode()
    assert out.returncode == 1 and "table structure child failed: RuntimeError" in err
    assert "secret cell text" not in err and "Quarterly-salaries" not in err and "Traceback" not in err


async def test_a_child_that_ends_before_the_permit_is_started_again_without_it() -> None:
    """The child prepare started ends while the request waits for its permit (its idle time ran out): the next start
    runs with no permit held, and the table is still answered."""
    s = supervisor()
    held = {"v": False}
    starts: list[bool] = []
    real_start = s._start

    async def start() -> None:
        starts.append(held["v"])
        await real_start()

    s._start = start  # type: ignore[method-assign]
    entries = {"n": 0}

    @contextlib.asynccontextmanager
    async def acquire(_wait_s: float, threads: int):  # noqa: ANN202
        entries["n"] += 1
        if entries["n"] == 1:
            proc = s._proc
            assert proc is not None
            proc.kill()
            await asyncio.wait_for(proc.wait(), 10)
        held["v"] = True
        try:
            yield threads
        finally:
            held["v"] = False

    meta = ts.TableRequestMeta.model_validate({"v": 1, "tables": [
        {"id": "t0", "image": "c0", "scale_factor": 1.0, "page_w": 100.0, "page_h": 100.0, "table_bbox": [0, 0, 8, 6], "cap": 10,
         "tokens": [{"id": 0, "bbox": [0, 0, 1, 1], "text": "x"}]},
    ]})
    try:
        results, refused = await ts.run_tables(meta, {"c0": PNG}, s, acquire, deadline=time.monotonic() + 60.0)
        assert refused is None and [r.status for r in results] == ["ok"]
        assert starts == [False, False] and entries["n"] == 2
    finally:
        await s.shutdown()
