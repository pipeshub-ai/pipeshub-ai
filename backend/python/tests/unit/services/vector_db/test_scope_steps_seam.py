"""The stepped-worker seam cannot be turned on in production: no product module passes a `steps=` of its own, and the seam
module reads no setting."""

from __future__ import annotations

import ast
from pathlib import Path

from app.services.vector_db import scope_steps

APP = Path(__file__).resolve().parents[4] / "app"


JOBS = ("ScopeRewriteJob", "ScopeBackfill", "ScopeSweep", "RecordIndexBackfill")


def _name(func: ast.expr) -> str:
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def test_no_product_code_hands_a_scope_job_a_steps_object_of_its_own() -> None:
    """Only a job passing on the `steps` it was given (the sweep to its rewrite job and back-fill) may name the argument."""
    passing = []
    for path in APP.rglob("*.py"):
        text = path.read_text()
        if not any(job in text for job in JOBS):
            continue
        for node in ast.walk(ast.parse(text, str(path))):
            if isinstance(node, ast.Call) and _name(node.func) in JOBS:
                passing += [f"{path.relative_to(APP)}:{node.lineno}" for kw in node.keywords
                            if kw.arg == "steps" and not (isinstance(kw.value, ast.Name) and kw.value.id == "steps")]
    assert not passing, passing


def test_the_seam_reads_no_setting_and_its_default_holds_nothing() -> None:
    source = Path(scope_steps.__file__).read_text()
    assert "os.environ" not in source and "getenv" not in source and "get_config" not in source
    assert type(scope_steps.NO_STEPS).__name__ == "_NoSteps"
