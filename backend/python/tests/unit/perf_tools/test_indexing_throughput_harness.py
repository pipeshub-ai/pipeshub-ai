"""Self-tests of the embedding-throughput harness (``tests/perf/indexing_throughput``): fast, no embedding stack.

The harness is only worth its numbers if the provider counts what a client *offered* (every request received, 429s included),
if the gates return the right reason code for each failure, and if the multi-process driver really runs several processes
against one provider. Each test here fails on the mistake it names; the negative controls show the broken variant passing.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from aiohttp.test_utils import TestClient, TestServer

from tests.perf.indexing_throughput import driver, gates
from tests.perf.indexing_throughput import fake_provider as fp
from tests.perf.indexing_throughput.scenarios import (
    CONTROL_IDS,
    PARITY,
    SCENARIOS,
    T1_IDS,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

REPO = Path(__file__).resolve().parents[5]
WORKFLOWS = REPO / ".github" / "workflows"


# --------------------------------------------------------------------------------------------------------------------
# The fake provider counts offered load
# --------------------------------------------------------------------------------------------------------------------

async def _client(**settings) -> TestClient:
    client = TestClient(TestServer(fp.make_app(fp.Settings(**{"base_ms": 1.0, "per_token_ms": 0.0, "jitter": 0.0, **settings}))))
    await client.start_server()
    return client


async def _post(client: TestClient, n_inputs: int = 1, model: str = "m") -> int:
    r = await client.post("/v1/embeddings", json={"model": model, "input": ["x" * 40] * n_inputs})
    await r.read()
    return r.status


async def test_offered_load_includes_requests_answered_429() -> None:
    # A bucket of 2 requests, refilled at 1 per minute: a slow host's six posts are not long enough for a third.
    client = await _client(rpm=1, burst_s=120.0)
    try:
        statuses = [await _post(client) for _ in range(6)]
        stats = await (await client.get("/stats")).json()
    finally:
        await client.close()
    assert statuses.count(200) == 2 and statuses.count(429) == 4, statuses
    assert stats["offered_requests"] == 6, "offered load must count every request received, 429s included"
    assert stats["accepted_requests"] == 2 and stats["limited"] == 4
    assert stats["window_max"]["offered_requests_60s"] == 6, stats["window_max"]
    assert stats["window_max"]["offered_requests_10s"] == 6
    assert stats["window_max"]["accepted_requests_60s"] == 2, "accepted load is a second series"
    each = fp._tokens("x" * 40)  # counted with the client's tokenizer (cl100k), not as characters / 4
    assert stats["totals"]["offered_tokens"] == 6 * each and stats["totals"]["accepted_tokens"] == 2 * each


def _row(offered: int, limited: int, seconds: int = 100, limit_rpm: float = 3, **extra) -> dict:
    """A run of ``seconds`` with the offered / limited counts spread evenly over it."""
    tl: dict[int, list[int]] = {}
    for s in range(seconds):
        r = [0] * fp.ROW_WIDTH
        r[fp.OFF_REQ] = offered // seconds
        r[fp.LIM_REQ] = limited // seconds
        r[fp.OFF_TOK] = 10 * r[fp.OFF_REQ]
        r[fp.ACC_TOK] = 10 * (r[fp.OFF_REQ] - r[fp.LIM_REQ])
        tl[s] = r
    return {"timeline": tl, "duration_s": seconds, "rpm": limit_rpm, "tpm": 1e9, "records_failed": 0, **extra}


def test_negative_control_accepted_only_counting_misses_an_overrun() -> None:
    """A provider that counted only accepted requests (the harness before this change) cannot see a client over the limit."""
    offered = _row(offered=1200, limited=1000, limit_rpm=600)           # 12 requests/s offered; 600 RPM = 10/s allowed
    assert gates.evaluate_window(offered)["reasons"] == ["over_limit_60s"], "an offered overrun must be reported"
    accepted_only = {**offered, "timeline": {s: [r[fp.OFF_REQ] - r[fp.LIM_REQ], *r[1:]] for s, r in offered["timeline"].items()}}
    assert gates.evaluate_window(accepted_only)["verdict"] == "PASS", "control: counting accepted load alone hides the overrun"


def test_a_body_cut_off_by_the_sender_leaves_no_traceback_in_the_provider_log(tmp_path: Path) -> None:
    """The driver cancels in-flight requests at the end of a run; the provider process must not log a traceback per cut body.

    Runs the provider as its own process (as the driver does): the traceback is written by the web server's logger there.
    """
    import json
    import socket
    import time
    import urllib.request

    def stats() -> dict:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/stats", timeout=5) as r:
            return json.loads(r.read())

    def until(condition, what: str) -> None:
        deadline = time.monotonic() + 15
        while not condition():
            assert time.monotonic() < deadline, f"timed out waiting for {what}"
            time.sleep(0.02)

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    log = tmp_path / "provider.log"
    with log.open("w") as fh:
        proc = subprocess.Popen([sys.executable, "-m", "tests.perf.indexing_throughput.fake_provider", "--port", str(port)],
                                cwd=driver.PYTHON_ROOT, stdout=fh, stderr=subprocess.STDOUT)
        try:
            until(lambda: _answers(port), "the provider to listen")
            body = json.dumps({"model": "m", "input": ["x" * 100] * 5000}).encode()
            for n, cut in enumerate((0.1, 0.5, 0.9), start=1):
                with socket.create_connection(("127.0.0.1", port)) as c:
                    c.sendall(b"POST /v1/embeddings HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                              b"Content-Length: %d\r\n\r\n" % len(body) + body[: int(len(body) * cut)])
                    until(lambda n=n: stats()["bodies_started"] == n, f"request {n} to reach the provider")
                    c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")  # close with a reset
                until(lambda n=n: stats()["bodies_cut"] == n, f"cut body {n} to be handled")
        finally:
            proc.terminate()
            proc.wait(timeout=10)
    text = log.read_text()
    assert "Traceback" not in text and "Connection lost" not in text, text[:2000]


def _answers(port: int) -> bool:
    import socket

    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
        return True
    except OSError:
        return False


async def test_load_is_counted_at_receipt_not_at_completion() -> None:
    """A request still in flight is already offered, in the second it arrived."""
    client = await _client(base_ms=1500.0)
    t0 = client.server.app[fp.BOX]["state"].t0
    try:
        sent = time.monotonic()
        slow = asyncio.create_task(_post(client))
        deadline = asyncio.get_running_loop().time() + 10
        while True:
            stats = await (await client.get("/stats")).json()
            if stats["offered_requests"] or asyncio.get_running_loop().time() > deadline:
                break
            await asyncio.sleep(0)
        seen = time.monotonic()
        assert stats["offered_requests"] == 1, "the request in flight was not counted at receipt"
        # The provider's clock starts before the server does, so on a busy host the receipt can fall after second 0.
        rows = {int(k): r[fp.OFF_REQ] for k, r in stats["timeline"].items() if r[fp.OFF_REQ]}
        assert len(rows) == 1 and set(rows.values()) == {1}, rows
        assert int(sent - t0) <= next(iter(rows)) <= int(seen - t0), (rows, sent - t0, seen - t0)
        assert await slow == 200
    finally:
        await client.close()


async def test_query_requests_are_counted_apart_and_share_the_buckets() -> None:
    # A bucket of one request refilled once a minute: a slow runner cannot refill it between posts.
    client = await _client(rpm=1, burst_s=60.0)
    try:
        assert await _post(client, model="query-x") == 200
        assert await _post(client, model="query-x") == 429
        assert await _post(client, model="index-x") == 429
        stats = await (await client.get("/stats")).json()
    finally:
        await client.close()
    assert stats["totals"]["query_offered_requests"] == 2 and stats["totals"]["query_limited_requests"] == 1
    assert stats["offered_requests"] == 3


def test_window_max_is_a_sliding_window_over_idle_seconds() -> None:
    series = {0: 5, 1: 5, 59: 5, 60: 7, 130: 100}
    assert fp.window_max(series, 60) == 100
    assert fp.window_max({0: 5, 1: 5, 59: 5, 60: 7}, 60) == 17, "seconds 1..60 hold 5 + 5 + 7"
    assert fp.window_max({0: 3, 9: 4, 10: 9}, 10) == 13
    assert fp.window_max({}, 10) == 0


# --------------------------------------------------------------------------------------------------------------------
# Gates: one reason code per failure, over the middle 80% of the run
# --------------------------------------------------------------------------------------------------------------------

def _t1_row(accepted_rps: float, limited_rps: float = 0.0, failed: int = 0, seconds: int = 100,
            limit_rpm: float = 6000, only_seconds: range | None = None) -> dict:
    tl: dict[int, list[int]] = {}
    for s in range(seconds):
        r = [0] * fp.ROW_WIDTH
        live = only_seconds is None or s in only_seconds
        r[fp.OFF_REQ] = int(accepted_rps + limited_rps) if live else int(accepted_rps)
        r[fp.LIM_REQ] = int(limited_rps) if live else 0
        r[fp.ACC_TOK] = 10 * int(accepted_rps)
        tl[s] = r
    return {"timeline": tl, "duration_s": seconds, "rpm": limit_rpm, "tpm": 1e12, "records_failed": failed}


@pytest.mark.parametrize("row, reasons", [
    (_t1_row(85), []),                                              # 85 of 100 requests/s: above the 80% target
    (_t1_row(60), ["under_target"]),
    (_t1_row(85, limited_rps=5), ["throttled"]),                    # 5 of 90 offered answered 429 (5.6%)
    (_t1_row(85, failed=1), ["failed_records"]),
    (_t1_row(40, limited_rps=30, failed=2), ["under_target", "throttled", "failed_records"]),
    (_t1_row(85, limited_rps=30, only_seconds=range(0, 9)), []),    # 429s only in the first 10%: outside the window
    (_t1_row(85, limited_rps=30, only_seconds=range(90, 100)), []), # and in the last 10%
    (_t1_row(85, limited_rps=30, only_seconds=range(9, 81)), ["throttled"]),
    # RPM binds and most requests are answered 429: 50 accepted of 110 offered per second against a limit of 100/s. Counting
    # the offered requests as achieved (110%) would hide the shortfall, so under_target must still be reported.
    (_t1_row(50, limited_rps=60), ["under_target", "throttled"]),
], ids=["pass", "under", "throttled", "failed", "all-three", "429-before-window", "429-after-window", "429-inside-window", "rpm-bound-many-429s"])
def test_t1_reason_codes_over_the_middle_80_percent(row: dict, reasons: list[str]) -> None:
    got = gates.evaluate_t1(row)
    assert got["reasons"] == reasons, got
    assert got["verdict"] == ("FAIL" if reasons else "PASS")
    assert got["numbers"]["window_s"] == [10, 90]


def test_window_follows_the_run_length() -> None:
    assert gates.middle_window(180) == (18, 162)
    assert gates.middle_window(900) == (90, 810)


def test_never_over_judges_every_60s_window_of_offered_load() -> None:
    ok = _row(offered=600, limited=0, seconds=60, limit_rpm=600)         # 10/s for 60 s = exactly the limit
    assert gates.evaluate_window(ok)["verdict"] == "PASS"
    over = _row(offered=660, limited=0, seconds=60, limit_rpm=600)
    got = gates.evaluate_window(over)
    assert got["reasons"] == ["over_limit_60s"] and got["numbers"]["offered_requests_60s"] == 660


def test_search_gate_reports_a_throttled_query() -> None:
    assert gates.evaluate_search({"query_limited": 0, "query_p95_ms": 400.0})["verdict"] == "PASS"
    assert gates.evaluate_search({"query_limited": 3, "query_p95_ms": 400.0})["reasons"] == ["query_throttled"]


# --------------------------------------------------------------------------------------------------------------------
# Expected failures on today's code
# --------------------------------------------------------------------------------------------------------------------

def _verdict(reasons: list[str]) -> dict:
    return {"verdict": "FAIL" if reasons else "PASS", "reasons": reasons, "numbers": {}}

# The entries the rows had before the limiter: kept here so the expected-fail machinery stays tested after every row passes.
BEFORE_THE_LIMITER = {
    "expected_fail_before_limiter": {
        "a_fast-r4": {
            "any_of": [
                "throttled",
                "failed_records"
            ],
            "allowed": [
                "throttled",
                "failed_records",
                "under_target"
            ]
        },
        "a_fast-r16": {
            "any_of": [
                "throttled",
                "failed_records"
            ],
            "allowed": [
                "throttled",
                "failed_records",
                "under_target"
            ]
        },
        "run4-p1": {
            "any_of": [
                "under_target"
            ],
            "allowed": [
                "under_target"
            ]
        },
        "run4-p4": {
            "any_of": [
                "under_target",
                "throttled"
            ],
            "allowed": [
                "under_target",
                "throttled",
                "failed_records"
            ]
        },
        "a_slow-r1": {
            "any_of": [
                "under_target"
            ],
            "allowed": [
                "under_target"
            ]
        },
        "t1e": {
            "any_of": [
                "under_target"
            ],
            "allowed": [
                "under_target"
            ]
        },
        "t1f": {
            "any_of": [
                "under_target"
            ],
            "allowed": [
                "under_target"
            ]
        }
    },
    "expected_fail_note": "any_of: the reason codes a row is expected to give, and at least one of them must appear. allowed: every code the row may give today. allowed is wider than any_of for two rows because a first run showed it: a_fast-* can also read under_target (a_fast-r4 gave 72% of the limit with 75% of requests answered 429), and run4-p4 can also lose a record (failed_records). A code outside allowed fails the row, so a new kind of failure is still caught."
}


def _check_expected_rows(expected: dict) -> None:
    """Only throughput rows may be listed (a promoted row is removed from the list and stays in ``T1_IDS``)."""
    assert set(expected) <= set(T1_IDS), "only the throughput rows are expected to fail before the limiter"
    assert not set(expected) & {f"parity-{k}" for k in PARITY} and not set(expected) & set(PARITY)
    for case, spec in expected.items():
        assert set(spec["any_of"]) <= set(spec["allowed"]) <= {"under_target", "throttled", "failed_records"}, case


def _check_widened(b: dict) -> None:
    """``allowed`` is wider than ``any_of`` only for ``a_fast-*`` (adds under_target) and ``run4-p4`` (adds failed_records)."""
    assert "under_target" in b["expected_fail_note"] and "failed_records" in b["expected_fail_note"]
    wider = {c: sorted(set(s["allowed"]) - set(s["any_of"])) for c, s in b["expected_fail_before_limiter"].items()
             if set(s["allowed"]) - set(s["any_of"])}
    documented = {"a_fast-r4": ["under_target"], "a_fast-r16": ["under_target"], "run4-p4": ["failed_records"]}
    assert wider == {c: v for c, v in documented.items() if c in b["expected_fail_before_limiter"]}


def test_expected_fail_rows_are_the_t1_rows_still_listed() -> None:
    _check_expected_rows(BEFORE_THE_LIMITER["expected_fail_before_limiter"])
    _check_expected_rows(gates.budgets()["expected_fail_before_limiter"])  # a promoted row may leave the live list


def test_widened_allowed_sets_are_the_documented_ones() -> None:
    _check_widened(BEFORE_THE_LIMITER)


def test_promoting_a_row_keeps_the_suite_green() -> None:
    """Deleting a row's entry (the README's step when a row starts to pass) must not break the structural checks."""
    import copy

    b = copy.deepcopy(BEFORE_THE_LIMITER)
    del b["expected_fail_before_limiter"]["a_fast-r4"]
    del b["expected_fail_before_limiter"]["run4-p4"]
    _check_expected_rows(b["expected_fail_before_limiter"])
    _check_widened(b)


def test_a_window_reason_outside_the_allowed_set_fails_an_expected_fail_row() -> None:
    """``run4-p4`` may not give ``over_limit_60s``: the window gate's reasons are judged against the same allowed set."""
    assert not gates.check_expected_fail("run4-p4", _verdict(["under_target"]), BEFORE_THE_LIMITER, window=_verdict([]))
    problems = gates.check_expected_fail("run4-p4", _verdict(["under_target"]), BEFORE_THE_LIMITER, window=_verdict(["over_limit_60s"]))
    assert problems and "window gate" in problems[0], problems


def test_a_t1_row_that_passes_fails_the_expected_fail_check() -> None:
    problems = gates.check_expected_fail("a_fast-r4", _verdict([]), BEFORE_THE_LIMITER)
    assert problems and problems[0].startswith("unexpected_pass"), problems


@pytest.mark.parametrize("case, reasons, ok", [
    ("a_fast-r4", ["throttled", "failed_records"], True),
    ("a_fast-r16", ["failed_records", "under_target"], True),
    ("a_fast-r4", ["under_target"], False),          # needs a 429 or a failed record, not only a low rate
    ("run4-p1", ["under_target"], True),
    ("run4-p1", ["under_target", "throttled"], False),
    ("run4-p4", ["under_target"], True),             # today about 57-60%
    ("run4-p4", ["throttled"], True),
    ("a_slow-r1", ["under_target"], True),
    ("t1e", ["under_target"], True),
    ("t1e", ["failed_records"], False),
])
def test_expected_fail_reason_codes(case: str, reasons: list[str], ok: bool) -> None:
    assert (not gates.check_expected_fail(case, _verdict(reasons), BEFORE_THE_LIMITER)) is ok


# --------------------------------------------------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------------------------------------------------

def test_t1e_is_one_loaded_process_among_four_live_ones() -> None:
    t1e, run4 = SCENARIOS["t1e"], SCENARIOS["run4-p1"]
    assert t1e.processes == 4 and t1e.records == (2, 0, 0, 0)
    # Before any limiter the idle processes send nothing: the load, the provider and the limit are run4-p1's.
    assert (t1e.rpm, t1e.tpm, t1e.latency, t1e.provider) == (run4.rpm, run4.tpm, run4.latency, run4.provider)
    assert sum(t1e.records) == sum(run4.records) == 2
    assert SCENARIOS["run4-p4"].records == (2, 2, 2, 2)


def test_rpm_search_is_rpm_bound_with_a_query_driver() -> None:
    sc = SCENARIOS["rpm_search"]
    assert sc.query_rpm_frac == gates.budgets()["search"]["query_share_of_rpm"] == 0.25
    assert (sc.rpm, sc.tpm) == (600, 10_000_000)
    assert sc.processes == 2 and sc.records == (4, 4)


def test_throughput_scenarios_match_their_definitions() -> None:
    assert SCENARIOS["a_fast-r4"].records == (4,) * 4 and SCENARIOS["a_fast-r16"].records == (16,) * 4
    assert (SCENARIOS["a_fast-r4"].rpm, SCENARIOS["a_fast-r4"].tpm) == (3000, 1_000_000)
    assert SCENARIOS["a_slow-r1"].latency == (2500.0, 0.5) and SCENARIOS["a_slow-r1"].records == (1,)
    assert SCENARIOS["run4-p1"].latency == (4000.0, 0.02) and SCENARIOS["run4-p1"].tpm == 1_000_000
    assert PARITY["local"].provider == "openAICompatible" and PARITY["no_rate_limit"].provider == "openAI"
    assert all(p.unlimited_provider and p.fixed_records == 5 for p in PARITY.values())


def test_burst_capacity_is_the_budget_not_a_copy() -> None:
    assert gates.budgets()["burst_s"] == fp.Settings().burst_s == 10, "the provider's bucket capacity is recorded in budgets.json"


# --------------------------------------------------------------------------------------------------------------------
# The multi-process driver
# --------------------------------------------------------------------------------------------------------------------

def test_driver_runs_several_processes_against_one_provider(tmp_path: Path) -> None:
    """Three OS processes, 40 requests each: the provider's receipt count is exactly what the processes say they sent."""
    sc = replace(SCENARIOS["run4-p4"], records=(1, 1, 1), rpm=60, tpm=1e9, latency=(30.0, 0.0))
    row = driver.run_scenario("run4-p4", sc, 5, worker="stub", stub_requests=40, stub_concurrency=4, work_dir=tmp_path)
    detail = row["processes_detail"]
    assert len(detail) == 3, "the driver must run one process per entry of `records`"
    assert [d["index"] for d in detail] == [0, 1, 2]
    sent = sum(d["sent"] for d in detail)
    assert sent == 120
    assert row["offered_requests"] == sent, "every request any process sent is offered load at the provider"
    assert sum(d["ok"] for d in detail) == row["accepted_requests"] <= 10 + 1, "a 10-request bucket at 60 RPM"
    assert sum(d["limited"] for d in detail) == row["limited"]
    assert row["window_max"]["offered_requests_60s"] == sent
    assert sum(x[fp.OFF_REQ] for x in row["timeline"].values()) == sent


def test_pct_is_nearest_rank() -> None:
    samples = [float(i) for i in range(1, 21)]
    assert driver.pct(samples, 95) == 19.0 and driver.pct(samples, 50) == 10.0 and driver.pct(samples, 100) == 20.0
    assert driver.pct([7.0], 95) == 7.0 and driver.pct([], 95) is None
    assert driver.pct([1.0, 2.0, 3.0, 4.0], 50) == 2.0


def test_a_late_reader_cannot_take_credit_back_from_the_bucket() -> None:
    """Two requests read their bodies out of order: the one with the older clock reading must not lower the level."""
    b = fp.Bucket(60.0, 10.0)
    t = b.t
    b.take(5)
    b.wait_for(1, t + 3.0)
    level, clock = b.level, b.t
    b.wait_for(1, t + 1.0)
    assert b.level >= level and b.t == clock, (b.level, level)


def test_the_child_runs_the_scenario_the_parent_was_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """An override of a registered scenario reaches the child process, not the registry's entry under the same name."""
    sc = replace(SCENARIOS["run4-p1"], records=(0,), docs_per_record=7, provider="openAICompatible")
    assert driver.scenario_from_arg(driver.scenario_arg(sc)) == sc
    seen: list = []

    async def fake_index(scenario, *_a, **_k) -> dict:
        seen.append(scenario)
        return {"role": "index"}

    monkeypatch.setattr(driver, "child_index", fake_index)
    args = driver.argparse.Namespace(scenario="run4-p1", scenario_json=driver.scenario_arg(sc), role="index", index=0,
                                     server="x", duration=1.0, sync_dir="x", seed=1)
    driver.child_main(args)
    assert seen == [sc] and seen[0].records == (0,) and seen[0].docs_per_record == 7


def test_the_driver_runs_where_the_vector_traffic_governor_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tree without ``app.services.vector_db.traffic`` runs the embedding cases with the store as it is."""
    monkeypatch.setitem(sys.modules, "app.services.vector_db.traffic", None)       # an import of it raises ImportError
    marker = object()
    assert driver._governed(marker) is marker


async def test_the_production_store_builds_for_every_provider_the_scenarios_use(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stub worker never reaches ``_build_store``, so a missing import or a changed ``VectorStore`` would otherwise
    fail only in the nightly job, in every index and query process. Built unlimited: a limited row needs the shared store."""
    from unittest.mock import AsyncMock

    from app.modules.transformers.vectorstore import VectorStore
    from app.services.vector_db.sparse_embeddings import SparseEmbedder

    # The dense build is what this checks. The BM25 model is on disk only in the shard that runs its golden test
    # (unit-test.yml, needs_bm25), and a unit test cannot download it.
    monkeypatch.setattr(SparseEmbedder, "_ensure_initialized", AsyncMock())

    root = logging.getLogger()
    level = root.level
    client = await _client()
    server = str(client.make_url("")).rstrip("/")
    by_provider = {sc.provider: replace(sc, unlimited_provider=True) for sc in (*SCENARIOS.values(), *PARITY.values())}
    try:
        for sc in by_provider.values():
            for model in ("text-embedding-3-small", "query-text-embedding-3-small"):
                vs, vsmod = await driver._build_store(sc, server, model)
                assert isinstance(vs, VectorStore) and vsmod.VectorStore is VectorStore
                assert vs.dense_embeddings is not None and vs.embedding_provider == sc.provider
                assert vs.embedding_size == fp.Settings().dim, "the dimension comes from a probe of the fake provider"
        stats = await (await client.get("/stats")).json()
    finally:
        await client.close()
        root.setLevel(level)
    assert set(by_provider) == {"openAI", "openAICompatible"}
    assert stats["offered_requests"] == 2 * len(by_provider), "one dimension probe per store, sent to the fake provider"


def test_driver_reports_a_process_that_fails_to_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(driver, "READY_TIMEOUT_S", 20.0)
    sc = replace(SCENARIOS["run4-p1"], records=(1,))
    monkeypatch.setattr(driver, "scenario_arg", lambda _sc: "{not json")           # the child cannot read its scenario
    with pytest.raises(RuntimeError, match="exited"):
        driver.run_scenario("run4-p1", sc, 2, worker="stub", work_dir=tmp_path)


# --------------------------------------------------------------------------------------------------------------------
# Wiring: the workflow and the registry that keeps `slow` lanes honest
# --------------------------------------------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _fresh_tokenizer() -> Iterator[None]:
    """The fake provider caches its tokenizer (or the failure to load one) for the process; no test inherits another's."""
    fp._encoder.cache_clear()
    yield
    fp._encoder.cache_clear()


def _speed_job(name: str) -> str:
    """One job of speed.yml as written, with the comment above it: the file holds every other benchmark too."""
    text = (WORKFLOWS / "speed.yml").read_text()
    section = next(s for s in re.split(r"^  # -{20,}\n", text, flags=re.M) if re.search(rf"^  {name}:$", s, re.M))
    assert len(re.findall(r"^  [\w-]+:$", section, re.M)) == 1, f"the section of {name} holds one job"
    return section


def test_workflow_is_wired() -> None:
    text = _speed_job("embedding-throughput")
    assert "EMBED_PERF: '1'" in text or 'EMBED_PERF: "1"' in text
    assert "tests/perf/indexing_throughput" in text and "assert_no_skips.py" in text and "--collected" in text
    assert "pull_request" not in text, "a 90 s-per-case benchmark does not run on pull requests"
    assert "FASTEMBED_CACHE_PATH:" in text and "Cache fastembed model" in text, "the sparse model comes from a cache, not the hub, every night"
    assert "hashFiles(format('{0}/" not in text and "hashFiles(runner.temp" not in text, "hashFiles reads only the workspace, never runner.temp"
    report_step = text.split("No skipped case, and every case ran", 1)[1].split("- name:", 1)[0]
    assert "if: always()" in report_step, "a missing junit report must fail the step, not skip it"
    longest = int(re.search(r'"\$DURATION_INPUT" -le (\d+)', text).group(1))
    timeout = int(re.search(r"--timeout=(\d+)", text).group(1))
    assert longest + 180 <= timeout, "a case at the longest accepted duration must fit its test timeout"
    # Every timed run of the whole set, at the longest duration, plus a minute each for start-up and drain, fits the job.
    job_minutes = int(re.search(r"timeout-minutes:\s*(\d+)", text).group(1))
    timed_runs = len(T1_IDS) + len(CONTROL_IDS) + 2 * (len(CONTROL_IDS) - 1) + 1  # rows, controls, the paired rows, search
    assert timed_runs * (longest + 60) <= job_minutes * 60, "the full set at the longest accepted duration must fit the job's timeout"
    indexing = _speed_job("indexing-benchmark")
    runner = re.search(r"^\s*runs-on: runs-on=.*?/(runner=[\w-]+)/", indexing, re.M)
    assert runner and re.search(rf"^\s*runs-on: runs-on=.*?/{runner.group(1)}/", text, re.M), "the 4-CPU runner of the indexing benchmark"


def test_public_text_of_the_harness_has_no_plan_labels_or_private_words() -> None:
    files = [*(driver.PYTHON_ROOT / "tests" / "perf" / "indexing_throughput").glob("*.*")]
    assert len(files) >= 7
    # Built from pieces so that this test does not contain the words it forbids.
    labels = re.compile(r"\b(T16?|B-QP95|B-SMALL|S1|" + "E" + "E|D-\\d+|R-\\d+|TC-\\d+|QA-\\S+|Run 4)\\b")  # plan labels, internal ids
    words = re.compile("|".join(["auto" + "scal", "enter" + "prise", "ten" + "ant", "bil" + "ling", "cust" + "omer",
                                 "the pl" + r"an\b", "production evi" + "dence"]), re.I)
    texts = {f.name: f.read_text() for f in files if f.suffix != ".pyc"} | {"speed.yml, embedding": _speed_job("embedding-throughput")}
    hits = [f"{name}:{n}: {line.strip()[:80]}" for name, text in texts.items() for n, line in enumerate(text.splitlines(), 1)
            if labels.search(line) or words.search(line)]
    assert not hits, hits


def test_the_slow_lane_is_registered_with_its_gate_run() -> None:
    registry = driver.PYTHON_ROOT / "tests" / "cohesion" / "test_c25_slow_lanes.py"
    if not registry.exists():  # a checkout without the cohesion suite has no registry to keep honest
        pytest.skip(f"{registry.relative_to(driver.PYTHON_ROOT)} is not in this checkout, so the registry cannot be checked")
    assert "tests/perf/indexing_throughput/test_embed_throughput.py" in registry.read_text()


def test_a_missing_slow_lane_registry_is_a_skip_not_a_silent_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(driver, "PYTHON_ROOT", tmp_path)
    with pytest.raises(pytest.skip.Exception, match="registry cannot be checked"):
        test_the_slow_lane_is_registered_with_its_gate_run()


def test_perf_cases_skip_without_the_switch_and_every_case_id_is_collected() -> None:
    """Collected without EMBED_PERF the cases skip (a laptop run); the CI job sets it and fails on any skip."""
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/perf/indexing_throughput", "--collect-only", "-o", "addopts=", "-p", "no:cacheprovider"],
        cwd=driver.PYTHON_ROOT, capture_output=True, text=True, env={k: v for k, v in os.environ.items() if k != "EMBED_PERF"},
        timeout=120, check=False,
    ).stdout
    for case in (*T1_IDS, "local", "no_rate_limit"):
        assert f"[{case}]" in out, case
    assert "test_search_headroom" in out


# --------------------------------------------------------------------------------------------------------------------
# Config hash: byte-identical before the limiter (expected PASS today)
# --------------------------------------------------------------------------------------------------------------------

HASH_FIXTURES = {
    "openai": [{"provider": "openAI", "isDefault": True, "configuration": {"model": "text-embedding-3-small", "apiKey": "k"}}],
    "openai_endpoint": [{"provider": "openAI", "isDefault": True, "configuration": {
        "model": "text-embedding-3-small", "apiKey": "k", "endpoint": "https://example.test/v1", "dimensions": 1536}}],
    "compatible_private": [{"provider": "openAICompatible", "isDefault": True, "configuration": {
        "model": "m", "apiKey": "k", "endpoint": "http://litellm:4000/v1"}}],
    "bedrock": [{"provider": "bedrock", "isDefault": False, "configuration": {
        "model": "amazon.titan-embed-text-v2:0", "region": "us-east-1", "awsAccessKeyId": "a", "awsAccessSecretKey": "s"}}],
}


def test_embedding_config_hash_is_byte_identical(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.utils.aimodels import embedding_config_hash

    # The identity-forwarding fingerprint inside the hash is keyed with a salt that is random per process
    # (app/services/model_identity/settings.py); a literal is only comparable with the salt fixed.
    monkeypatch.setattr("app.services.model_identity.settings._FINGERPRINT_SALT", b"\0" * 16)

    golden = gates.budgets()["hash_golden"]
    assert set(golden) == set(HASH_FIXTURES)
    for name, cfg in HASH_FIXTURES.items():
        assert embedding_config_hash(cfg) == golden[name], name
        # A key the hash does not read must not change it: the limiter's setting is not part of the model's identity.
        with_extra = [{**cfg[0], "configuration": {**cfg[0]["configuration"], "rateLimit": {"requestsPerMinute": 3000}}}]
        assert embedding_config_hash(with_extra) == golden[name], f"{name}: an unknown configuration key changed the hash"
    assert embedding_config_hash(None) == "default"


def test_a_limited_row_never_runs_unlimited_where_the_tree_has_a_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    limited, free = SCENARIOS["t1f"], replace(SCENARIOS["t1f"], unlimited_provider=True)
    monkeypatch.setattr(gates, "limiter_in_tree", lambda: False)
    assert not driver.limiter_bound(limited), "no limiter in the tree: the row runs the pre-limiter code"
    monkeypatch.setattr(gates, "limiter_in_tree", lambda: True)
    assert driver.limiter_bound(limited) and not driver.limiter_bound(free)
    monkeypatch.delenv("EMBED_PERF_REDIS_URL", raising=False)
    with pytest.raises(RuntimeError, match="EMBED_PERF_REDIS_URL"):
        asyncio.run(driver._build_store(limited, "http://127.0.0.1:1", "m"))
    assert driver._s1_probes(limited)["limiter_bound"] is True and driver._s1_probes(free)["limiter_bound"] is False


def test_rows_are_expected_to_fail_only_in_a_tree_without_the_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    budget = {"expected_fail_before_limiter": {"some-row": {"any_of": ["under_target"], "allowed": ["under_target"]}}}
    monkeypatch.setattr(gates, "limiter_in_tree", lambda: False)
    assert gates.expected_failures(budget) == budget["expected_fail_before_limiter"]
    monkeypatch.setattr(gates, "limiter_in_tree", lambda: True)
    assert gates.expected_failures(budget) == {}


def test_the_tokenizer_cache_is_filled_by_a_count() -> None:
    assert fp._tokens("two words") >= 1
    assert fp._encoder.cache_info().currsize == 1


def test_the_tokenizer_cache_starts_empty_in_the_next_test() -> None:
    assert fp._encoder.cache_info().currsize == 0
