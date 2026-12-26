"""Service code parses and writes JSON with the standard library json module, not orjson.

orjson 3.13.0, the newest release when this was written, has memory-safety bugs in ``dumps`` and can mix up object keys
in ``loads`` (CVE-2026-120506, CVE-2026-111186, CVE-2026-111182). What the services encode and parse can come from outside.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
IMPORT = re.compile(r"^\s*(?:import\s+(?:[^#\n]*,\s*)?orjson\b|from\s+orjson\b)", re.MULTILINE)
# Writes one flat float16 numpy array, numbers only; stdlib json is about 12x slower on a 1,536-wide vector.
ALLOWED = {"app/services/vector_db/pgvector/writes.py"}


def test_no_service_module_imports_orjson() -> None:
    offenders = [
        str(path.relative_to(ROOT))
        for folder in ("app", "harness_core")
        for path in sorted((ROOT / folder).rglob("*.py"))
        if IMPORT.search(path.read_text(encoding="utf-8", errors="replace"))
        and str(path.relative_to(ROOT)) not in ALLOWED
    ]
    assert not offenders, f"import orjson in: {offenders}"


@pytest.mark.parametrize(("line", "found"), [
    ("import orjson", True),
    ("    import json, orjson", True),
    ("import orjson as fast, json", True),
    ("from orjson import loads", True),
    ("import json  # not json, orjson", False),
    ("import orjson_like", False),
])
def test_the_pattern_finds_every_form_of_the_import(line: str, found: bool) -> None:
    assert bool(IMPORT.search(f"import os\n{line}\n")) is found
