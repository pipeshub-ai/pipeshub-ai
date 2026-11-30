"""QA-N1a-46: the load step's GC gate (deployment/neo4j/ci/gc_stats.py) tells G1's designed fallback from thrash."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

CI = next(p for p in Path(__file__).resolve().parents if (p / "deployment/neo4j/ci/gc_stats.py").exists()) / "deployment/neo4j/ci"
_spec = importlib.util.spec_from_file_location("gc_stats", CI / "gc_stats.py")
gc_stats = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
sys.modules["gc_stats"] = gc_stats
_spec.loader.exec_module(gc_stats)  # type: ignore[union-attr]

# Lines in the shape of the store's -Xlog:gc:file=...:uptime,tags output (from the round-7 run on a store aged by product texts).
YOUNG = "[{t}s][gc] GC({n}) Pause Young (Normal) (G1 Evacuation Pause) 700M->300M(1280M) 5.0ms"
FORCED = ["[{t}s][gc] GC({n}) Pause Full (Diagnostic Command) 568M->142M(1280M) 97.2ms",
          "[{t}s][gc] GC({n}) Pause Full (Heap Inspection Initiated GC) 142M->142M(1280M) 97.4ms"]
RECOVERS = "[{t}s][gc] GC({n}) Pause Full (G1 Compaction Pause) 1278M->475M(1280M) 159.5ms"
THRASH = "[{t}s][gc] GC({n}) Pause Full (G1 Compaction Pause) 1278M->1277M(1280M) 400.0ms"


def run(tmp_path: Path, lines: list[str], *flags: str) -> int:
    log = tmp_path / "gc.log"
    log.write_text("\n".join(line.format(t=f"{10 + i}.0", n=i) for i, line in enumerate(lines)) + "\n")
    return gc_stats.main(["x", str(log), "0", "100", *flags])


def test_forced_full_gcs_are_not_counted(tmp_path: Path) -> None:
    assert run(tmp_path, [YOUNG, *FORCED, YOUNG], "--max-full", "0") == 0


def test_one_full_gc_that_recovers_passes_the_recovery_gate_and_fails_the_zero_gate(tmp_path: Path) -> None:
    assert run(tmp_path, [YOUNG, RECOVERS, YOUNG], "--full-recovers-to-permille", "750") == 0
    assert run(tmp_path, [YOUNG, RECOVERS, YOUNG], "--max-full", "0") == 1  # the round-6 gate: too strict for G1's designed fallback


def test_thrash_fails_the_recovery_gate(tmp_path: Path) -> None:
    """The suite-aged store of QA round 6: Full GCs that leave the heap at 1277 of 1280 MiB."""
    assert run(tmp_path, [YOUNG, THRASH, YOUNG], "--full-recovers-to-permille", "750") == 1
    assert run(tmp_path, [YOUNG, RECOVERS, THRASH], "--full-recovers-to-permille", "750") == 1


def test_a_window_with_no_pause_is_a_failure_not_a_pass(tmp_path: Path) -> None:
    assert run(tmp_path, [], "--full-recovers-to-permille", "750") == 1


# The gate the nightly applies, read from the script itself so the test cannot drift from it, on the real logs of both sides.
FIXTURES = Path(__file__).parent / "fixtures"
SCRIPT = (CI / "lmin-sequence.sh").read_text()


def _flags() -> list[str]:
    import re

    return re.search(r'^LOAD_GC_FLAGS="([^"]+)"', SCRIPT, re.M).group(1).split()  # type: ignore[union-attr]


def _gate(tmp_path: Path, name: str, window: tuple[float, float] | None = None) -> tuple[int, dict[str, float]]:
    import gzip

    log = tmp_path / "gc.log"
    log.write_bytes(gzip.open(FIXTURES / name).read())
    lines = log.read_text().splitlines()
    first = float(lines[0][1 : lines[0].index("s]")])
    last = float(lines[-1][1 : lines[-1].index("s]")])
    first, last = window or (first, last)
    return gc_stats.main(["x", str(log), str(first), str(last), *_flags()]), gc_stats.stats(lines, first, last)


def test_the_nightly_gate_fails_on_qas_round_6_aged_store(tmp_path: Path) -> None:
    """QA-N1a-54: 19 Full GCs in 50 s, GC share 27 %, each recovering only to 806-809 MiB (under 75 % of 1280, so recovery alone passes it)."""
    rc, s = _gate(tmp_path, "gc-r6-aged-store-suite-residue.log.gz", (11200.0, 11250.0))  # QA's 50 s window
    assert (s["full"], round(s["share_permille"] / 10)) == (19, 27)
    assert s["full_after_max"] * 1000 <= 750 * s["heap"]  # why a recovery-only gate passed it
    assert rc == 1


def test_the_nightly_gate_passes_the_product_aged_stores(tmp_path: Path) -> None:
    """Seed 52817: one recovered Full GC (1278 -> 475 MiB), share 5.1 %; seed 66342: none, share 6.9 %."""
    for name, full in (("gc-r7-product-aged-seed52817.log.gz", 1), ("gc-r7-product-aged-seed66342.log.gz", 0), ("gc-r7-product-aged-seed40961.log.gz", 1)):
        rc, s = _gate(tmp_path, name)
        assert s["full"] == full and rc == 0, (name, s)


def test_each_condition_of_the_gate_can_fail_alone(tmp_path: Path) -> None:
    flags = _flags()
    assert {"--max-full", "--max-share-permille", "--full-recovers-to-permille"} <= set(flags)
    assert run(tmp_path, [YOUNG, RECOVERS, RECOVERS, RECOVERS, YOUNG], *flags) == 1  # count only
    assert run(tmp_path, [YOUNG, THRASH, YOUNG], *flags) == 1  # recovery only
    slow = "[{t}s][gc] GC({n}) Pause Young (Normal) (G1 Evacuation Pause) 700M->300M(1280M) 9000.0ms"
    assert run(tmp_path, [slow, slow], *flags) == 1  # share only


def test_qas_two_synthetic_thrashes_fail_and_the_limit_case_passes(tmp_path: Path) -> None:
    """QA-N1a-55: a diluted 60 s burst inside 600 s, and young collections that free nothing with no Full GC, passed the 7b gate."""
    Y = "Pause Young (Normal) (G1 Evacuation Pause)"
    F = "Pause Full (G1 Compaction Pause)"

    def write(rows: list[tuple[float, str, int, int, float]]) -> list[str]:
        return [f"[{t:.3f}s][gc] GC({i}) {k} {b}M->{a}M(1280M) {ms:.3f}ms" for i, (t, k, b, a, ms) in enumerate(sorted(rows))]

    def gate(lines: list[str], end: float) -> int:
        log = tmp_path / "s.log"
        log.write_text("\n".join(lines) + "\n")
        return gc_stats.main(["x", str(log), "0", str(end), *_flags()])

    burst = [(t, Y, 1278, 1270, 180.0) for t in range(0, 60)] + [(20.5, F, 1279, 947, 300.0), (40.5, F, 1279, 947, 300.0)]
    burst += [(t, Y, 900, 300, 5.0) for t in range(60, 600, 5)]
    assert gate(write(burst), 600) == 1
    assert gate(write([(t, Y, 1279, 1275, 99.0) for t in range(0, 300)]), 300) == 1
    assert gate(write([(t, Y, 1200, 960, 98.0) for t in range(0, 100)] + [(50.5, F, 1279, 960, 100.0), (70.5, F, 1279, 960, 100.0)]), 100) == 0
