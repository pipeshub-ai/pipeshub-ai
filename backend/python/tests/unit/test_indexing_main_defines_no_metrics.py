"""``indexing_main`` is run as ``__main__`` and imported again by the container's wiring, so it must not register a metric at import: the
second execution raises ``DuplicateTimeseries`` and the service exits (the native bundle's smoke test, linux-x64 and macos-arm64)."""
from __future__ import annotations

import ast
from pathlib import Path

MAIN = Path(__file__).resolve().parents[2] / "app" / "indexing_main.py"
INSTRUMENTS = {"counter", "gauge", "histogram"}


def test_indexing_main_registers_no_metric_at_module_level() -> None:
    tree = ast.parse(MAIN.read_text(encoding="utf-8-sig"))
    found = [
        n.lineno for top in tree.body for n in ast.walk(top)
        if not isinstance(top, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        and isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in INSTRUMENTS
        and "METRICS_BACKEND" in ast.unparse(n.func.value)
    ]
    assert found == [], f"metrics defined at import in indexing_main (lines {found}); define them in a module under app/modules/indexing/"


def test_the_recovery_counters_are_one_object_whatever_imports_them() -> None:
    from app import indexing_main
    from app.modules.indexing import recovery_metrics

    assert indexing_main.FOREIGN_ORG_WAITING_RECORDS is recovery_metrics.FOREIGN_ORG_WAITING_RECORDS
    assert indexing_main.INDEX_NOT_READY_SKIPS is recovery_metrics.INDEX_NOT_READY_SKIPS
