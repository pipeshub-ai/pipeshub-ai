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
