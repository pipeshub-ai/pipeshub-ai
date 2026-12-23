"""Service code parses and writes JSON with the standard library json module, not orjson."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
IMPORT = re.compile(r"^\s*(?:import\s+orjson\b|from\s+orjson\b)", re.MULTILINE)


def test_no_service_module_imports_orjson() -> None:
    offenders = [
        str(path.relative_to(ROOT))
        for folder in ("app", "harness_core")
        for path in sorted((ROOT / folder).rglob("*.py"))
        if IMPORT.search(path.read_text(encoding="utf-8", errors="replace"))
    ]
    assert not offenders, f"import orjson in: {offenders}"
