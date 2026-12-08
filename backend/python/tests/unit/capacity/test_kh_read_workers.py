"""``KH_READ_WORKERS``: an operator's count wins (0 to 8); blank is 2 on a PostgreSQL install of at least 4 CPUs and 12 GiB, else 0."""

from __future__ import annotations

import pytest

from app.capacity.facts import CapacityFacts
from app.capacity.kh_read import kh_read_workers

GIB = 1 << 30


def _facts(cpus: float, mem_gib: float) -> CapacityFacts:
    return CapacityFacts(cpu_quota=cpus, cpu_affinity=64, cpu_host=64, mem_limit=int(mem_gib * GIB), mem_host=256 * GIB)


@pytest.mark.parametrize(
    ("cpus", "mem_gib", "want"),
    [(4, 12, 2), (8, 16, 2), (3.9, 64, 0), (16, 11.9, 0), (2, 8, 0)],
)
def test_blank_is_two_from_four_cpus_and_twelve_gib_on_postgres(cpus: float, mem_gib: float, want: int) -> None:
    assert kh_read_workers({"DATA_STORE": "postgres"}, _facts(cpus, mem_gib)) == want


@pytest.mark.parametrize("store", ["neo4j", "arangodb", "", "  "])
def test_blank_is_none_on_another_graph_store(store: str) -> None:
    assert kh_read_workers({"DATA_STORE": store}, _facts(16, 64)) == 0
    assert kh_read_workers({}, _facts(16, 64)) == 0


@pytest.mark.parametrize(("raw", "want"), [("0", 0), ("1", 1), (" 4 ", 4), ("8", 8), ("9", 8), ("100", 8), ("-2", 0)])
def test_a_set_count_wins_within_zero_to_eight(raw: str, want: int) -> None:
    for store in ("postgres", "neo4j"):
        assert kh_read_workers({"KH_READ_WORKERS": raw, "DATA_STORE": store}, _facts(1, 2)) == want


@pytest.mark.parametrize("raw", ["abc", "2.5", "1e3"])
def test_a_malformed_count_runs_none(raw: str) -> None:
    assert kh_read_workers({"KH_READ_WORKERS": raw, "DATA_STORE": "postgres"}, _facts(16, 64)) == 0


def test_blank_counts_as_unset() -> None:
    assert kh_read_workers({"KH_READ_WORKERS": "  ", "DATA_STORE": "postgres"}, _facts(16, 64)) == 2


def test_the_budget_overrides_size_the_container() -> None:
    env = {"DATA_STORE": "postgres", "PIPESHUB_CPU_BUDGET": "2"}
    assert kh_read_workers(env, _facts(16, 64)) == 0
    env = {"DATA_STORE": "postgres", "PIPESHUB_MEMORY_BUDGET": "8Gi"}
    assert kh_read_workers(env, _facts(16, 64)) == 0


@pytest.mark.parametrize(("raw", "want"), [("3", "3"), ("0", "0"), ("abc", "0")])
def test_the_cli_prints_the_count_process_monitor_starts(
    raw: str, want: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from app.capacity.__main__ import main

    monkeypatch.setenv("KH_READ_WORKERS", raw)
    assert main(["kh-read-workers"]) == 0
    assert capsys.readouterr().out == f"{want}\n"
