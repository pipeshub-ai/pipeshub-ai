"""The incremental/full crossover comes from measured costs, not a constant (G-43)."""
from app.modules.code_graph.build_cost import BuildCosts, crossover, prefer_full


def test_unmeasured_repos_have_no_crossover() -> None:
    assert crossover(BuildCosts()) is None
    assert not prefer_full(10**9, BuildCosts(full_ms=1000))


def test_the_crossover_is_full_cost_over_incremental_cost_per_record() -> None:
    costs = BuildCosts(full_ms=600_000, incremental_ms=20_000, incremental_records=200)   # 100 ms per record
    assert crossover(costs) == 6000
    assert not prefer_full(6000, costs) and prefer_full(6001, costs)


def test_a_cheaper_per_record_incremental_widens_the_window() -> None:
    slow = BuildCosts(full_ms=100_000, incremental_ms=10_000, incremental_records=100)
    fast = BuildCosts(full_ms=100_000, incremental_ms=1_000, incremental_records=100)
    assert crossover(fast) == 10 * crossover(slow)
