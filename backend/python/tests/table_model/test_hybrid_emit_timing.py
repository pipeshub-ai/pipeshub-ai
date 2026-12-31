"""Timing of the emit phase on x86 CI: the worker wall added per table page at 1 and 2 worker threads (the environment a lane
worker gets), and the model's seconds per table. The figures are printed and written to the job summary. With
``TABLE_EMIT_WALL_BAR_S`` set, an added wall per table page at 2 threads over it is a warning on the run, not a failure."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from app.modules.parsers.parse_pool_lanes import worker_thread_env


def run_timing(weights: str, threads: int) -> dict:
    env = {**os.environ, **worker_thread_env(threads, {"PDF_TABLE_MODEL_THREADS": ""})}
    out = subprocess.run(
        [sys.executable, "-m", "tests.table_model.emit_timing_run", weights, "3"], capture_output=True, text=True, env=env, timeout=900, check=False
    )
    lines = [x for x in out.stdout.splitlines() if x.startswith("TIMING ")]
    assert lines, out.stdout[-2000:] + out.stderr[-2000:]
    return json.loads(lines[-1][len("TIMING "):])


@pytest.fixture(scope="module")
def figures(weights) -> dict[int, dict]:
    return {n: run_timing(weights, n) for n in (1, 2)}


def test_the_worker_thread_budget_reaches_the_model(figures: dict[int, dict]) -> None:
    # the worker's lane threads go with each table and the model runs it with them
    for n, f in figures.items():
        host = f["host"]
        # the child's own fallback when the CPUs it may use cannot be read (``use_threads``)
        assert f["model_threads_used"] == [min(n, host.get("cpus_allowed") or host["cpu_count"] or 1)], f


def test_the_figures_are_measured_and_reported(figures: dict[int, dict]) -> None:
    lines = ["| worker threads | table pages | added wall per table page (median / max, s) | cpu added (s) | model s per table (median / mean) |", "|---|---|---|---|---|"]
    for n, f in figures.items():
        assert f["table_pages"] >= 5 and f["tables_timed"] >= 8
        lines.append(f"| {n} | {f['table_pages']} | {f['added_per_page_median']:.3f} / {f['added_per_page_max']:.3f} | {f['cpu_added_per_page_median']:.3f} | {f['model_seconds_per_table_median']:.3f} / {f['model_seconds_per_table_mean']:.3f} |")
    for n, f in figures.items():
        h = f["host"]
        lines += [
            "",
            f"threads {n}: model load {f['model_load_s']:.2f} s, first table {f['first_table_model_s']:.3f} s, later tables median {f['model_s_after_first_median']:.3f} s "
            f"(cpu {f['model_cpu_s_median']:.3f} s, round trip {f['round_trip_s_median']:.3f} s); child starts {f['child_starts']}, respawns {f['child_respawns']}, child threads {f['child_threads']}",
            f"threads {n}: cpu {h.get('cpu_model')}, cores {h['cpu_count']} (allowed {h.get('cpus_allowed')}), cgroup {h.get('cgroup_cpu_max')}, torch {h['torch']} threads here {h.get('torch_num_threads_here')}, env {h['thread_env']}",
        ]
    text = "\n".join(lines)
    print(text)
    print(figures[2]["host"].get("torch_config", ""))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write("### Hybrid emit timing (x86 runner)\n\n" + text + "\n")


def test_added_wall_per_table_page_at_two_threads_is_reported_against_the_bar(
    figures: dict[int, dict], capsys: pytest.CaptureFixture[str]
) -> None:
    bar = os.environ.get("TABLE_EMIT_WALL_BAR_S")
    if not bar:
        pytest.skip("no bar set")  # a local run; the workflow sets it and the job fails, never skips, without it
    added = figures[2]["added_per_page_median"]
    over = added > float(bar)
    text = f"added wall per table page at 2 threads: {added:.3f} s, {'over' if over else 'within'} the {float(bar):.1f} s bar"
    with capsys.disabled():  # GitHub reads the annotation from the job's log, at the start of a line
        print(f"\n::{'warning' if over else 'notice'} title=Hybrid emit timing::{text}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(f"\n{text}\n")
