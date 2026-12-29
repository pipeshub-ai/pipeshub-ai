"""Embedding-throughput scenarios against the production embedding loop and a rate-limited fake provider.

Runs only with ``EMBED_PERF=1`` (``speed.yml``, embedding sets it and then fails the job on any skip), because one case takes
``EMBED_PERF_DURATION`` seconds (default 90) plus the start-up of its processes. Locally::

    cd backend/python
    EMBED_PERF=1 EMBED_PERF_DURATION=45 python -m pytest tests/perf/indexing_throughput -k "t1e" -p no:cacheprovider

Each case prints its verdict and numbers and appends one JSON line to ``$EMBED_PERF_OUT`` (default: the test's temp dir).

Today's code has no limiter, so the throughput rows (one provider, several records at once: >= 80% of the limit, 429s < 1%, no failed
record) are asserted to FAIL, each with a reason code from ``budgets.json`` (``expected_fail_before_limiter``). Parity rows
(no ``rateLimit`` configured; local and remote) are asserted to PASS. A row that passes while it is still listed as expected to
fail fails with ``unexpected_pass``: the change that makes it pass deletes its entry, and the row is then a required PASS.
"""
from __future__ import annotations

import json
import os
import statistics
from pathlib import Path

import pytest

from tests.perf.indexing_throughput import driver, gates
from tests.perf.indexing_throughput.scenarios import (
    CONTROL_IDS,
    PARITY,
    SCENARIOS,
    T1_IDS,
    scaled,
)

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(os.environ.get("EMBED_PERF") != "1", reason="set EMBED_PERF=1 (speed.yml, embedding does)"),
]

DURATION = float(os.environ.get("EMBED_PERF_DURATION", "90"))
SEED = int(os.environ.get("EMBED_PERF_SEED", "1"))


def _out(tmp_path: Path) -> Path:
    return Path(os.environ.get("EMBED_PERF_OUT", str(tmp_path / "embed.jsonl")))


def _emit(path: Path, row: dict, **extra) -> None:
    slim = {k: v for k, v in row.items() if k not in ("timeline", "processes_detail")}
    line = json.dumps({**slim, **extra}, sort_keys=True, default=str)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(line + "\n")
    print(line, flush=True)


@pytest.mark.timeout(1500)
@pytest.mark.parametrize("case", T1_IDS)
def test_t1(case: str, tmp_path: Path) -> None:
    """Throughput rows: the three numbers together, over the middle 80% of the run, with the provider's receipt counts."""
    row = driver.run_scenario(case, SCENARIOS[case], DURATION, seed=SEED, work_dir=tmp_path)
    verdict = gates.evaluate_t1(row)
    window = gates.evaluate_window(row)
    _emit(_out(tmp_path), row, t1=verdict, window=window)
    # Today the driver never hands a failed record back (a failed record is not run again), so this cannot fail yet;
    # it starts to bite when the driver gains a redelivery path.
    assert row["deliveries_max_per_record"] <= 1, f"{case}: a record was delivered more than once"
    assert row["offered_requests"] > 0, f"{case}: the provider received nothing; the driver measured nothing"
    expected = gates.expected_failures()
    if case in expected:
        problems = gates.check_expected_fail(case, verdict, window=window)
        assert not problems, "\n".join(problems)
    else:
        assert verdict["verdict"] == "PASS", f"{case}: {verdict['reasons']} {verdict['numbers']}"
        assert window["verdict"] == "PASS", f"{case}: {window['reasons']} {window['numbers']}"


@pytest.mark.timeout(1500)
@pytest.mark.parametrize("case", CONTROL_IDS)
def test_control_without_a_rate_limit(case: str, tmp_path: Path) -> None:
    """The same row with no ``rateLimit`` configured and a provider that enforces nothing: how much of the nominal limit a process
    of this shape can supply at all. Recorded, not judged here; the rows that depend on how many records the process holds are read
    against it. The provider counts what it receives, so the number is tokens a minute over the row's nominal tokens a minute."""
    sc = scaled(SCENARIOS[case], unlimited_provider=True)
    row = driver.run_scenario(f"control-{case}", sc, DURATION, seed=SEED, work_dir=tmp_path)
    nominal = SCENARIOS[case].tpm
    numbers = gates.evaluate_t1(row)["numbers"]
    share = round(100.0 * numbers["achieved_tpm"] / nominal, 1)
    _emit(_out(tmp_path), row, control_of=case, control_pct_of_nominal=share)
    assert row["offered_requests"] > 0 and row["records_failed"] == 0, f"{case}: the control run failed {row['failure_reasons']}"


@pytest.mark.timeout(3000)
@pytest.mark.parametrize("case", [c for c in CONTROL_IDS if c != "t1f"])
def test_few_records_row_reaches_the_share_of_its_control(case: str, tmp_path: Path) -> None:
    """The real gate of the rows whose process holds one or two records (the floors in ``budgets.json`` only guard against a
    regression): with a limit the row reaches at least 85% of what the same process supplies with no limit and a provider that
    enforces nothing, both read as tokens a minute over the row's nominal tokens a minute."""
    sc = SCENARIOS[case]
    limited = driver.run_scenario(case, sc, DURATION, seed=SEED, work_dir=tmp_path / "limited")
    control = driver.run_scenario(f"control-{case}", scaled(sc, unlimited_provider=True), DURATION, seed=SEED, work_dir=tmp_path / "control")
    assert limited["records_failed"] == 0 and control["records_failed"] == 0, \
        f"{case}: failed records (limited {limited['failure_reasons']}, control {control['failure_reasons']}); a failed control is no ceiling"
    got = gates.evaluate_t1(limited)["numbers"]["achieved_tpm"]
    ceiling = gates.evaluate_t1(control)["numbers"]["achieved_tpm"]
    assert ceiling > 0, f"{case}: the control supplied nothing"
    _emit(_out(tmp_path), limited, relative_to_control=round(100.0 * got / max(1, ceiling), 1), control_tpm=ceiling)
    assert got >= 0.85 * ceiling, f"{case}: {got} tokens a minute with the limit, {ceiling} without one"


@pytest.mark.timeout(1500)
def test_search_headroom(tmp_path: Path) -> None:
    """Search-headroom scenario ``rpm_search``: indexing at the RPM limit plus queries at 25% of it, on the same key.

    Before the limiter this only proves the scenario runs and counts queries apart from indexing; the headroom numbers
    (query p95 against the query p95 baseline, no query 429s, indexing about 75%) are recorded, and judged once the limiter lands.
    """
    sc = SCENARIOS["rpm_search"]
    row = driver.run_scenario("rpm_search", sc, DURATION, seed=SEED, work_dir=tmp_path)
    verdict = gates.evaluate_search(row)
    _emit(_out(tmp_path), row, search=verdict, t1=gates.evaluate_t1(row))
    assert row["query_sent"] and row["query_sent"] >= 0.5 * DURATION * (sc.query_rpm_frac * sc.rpm) / 60, \
        f"the query driver sent {row['query_sent']} queries in {DURATION}s"
    assert abs(row["query_offered"] - row["query_sent"]) <= 1, \
        f"the provider counted {row['query_offered']} query requests, the driver sent {row['query_sent']}"
    assert row["offered_requests"] > row["query_offered"], "indexing offered no load"


@pytest.mark.timeout(900)
@pytest.mark.parametrize("variant", ["local", "no_rate_limit"])
def test_parity(variant: str, tmp_path: Path) -> None:
    """No ``rateLimit`` anywhere: the same batches, the same concurrency per record, no limiter work; expected PASS today.

    ``local`` is a self-hostable provider on a private address (the local-CPU path: today's sequential small batches);
    ``no_rate_limit`` is the remote path. Five records one after another against a provider that enforces nothing.
    """
    sc = PARITY[variant]
    b = gates.budgets()["parity"]
    row = driver.run_scenario(f"parity-{variant}", sc, 1, seed=SEED, work_dir=tmp_path)
    _emit(_out(tmp_path), row)
    golden = b["golden"][variant]
    facts = row["facts"]
    assert row["records_failed"] == 0 and row["records_completed"] == sc.fixed_records, row["failure_reasons"]
    assert facts["local_cpu_path"] == golden["local_cpu_path"], facts
    assert row["batch_sizes"] == golden["batch_sizes"], "request boundaries or count changed"
    assert row["peak_in_flight"] == golden["peak_in_flight"], "peak requests in flight per record changed"
    assert facts["limiter_store_calls"] == 0 and facts["reserve_calls"] == 0, facts
    assert row["limited"] == 0
    median_s = statistics.median(row["record_s"])
    lo, hi = b["throughput_band_s_per_record"][variant]
    assert lo <= median_s <= hi, f"median {median_s:.2f}s per record is outside the baseline band {lo}-{hi}s"
