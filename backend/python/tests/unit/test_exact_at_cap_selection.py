"""The exact-search rows at each vector store's cap are deselected, never skipped, unless EXACT_AT_CAP_GATE=1: the vector
store jobs select by store name (``-k qdrant``), which matches the rows' class names, and fail on any skip."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_MODULE = "tests/integration/vector_db/test_exact_search_real_backends.py"


def _collected(store: str, gate: str | None) -> list[str]:
    env = {k: v for k, v in os.environ.items() if k != "EXACT_AT_CAP_GATE"}
    if gate is not None:
        env["EXACT_AT_CAP_GATE"] = gate
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-o", "addopts=", "-p", "no:cacheprovider", _MODULE,
         "-m", "integration and not redis_restart and not stress and not resume_gate", "-k", store],
        cwd=_ROOT, env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert out.returncode in (0, 5), out.stdout + out.stderr
    return [line for line in out.stdout.splitlines() if "::" in line]


@pytest.mark.parametrize("store", ["qdrant", "opensearch", "redis"])
def test_a_store_job_collects_no_at_cap_row_without_the_gate(store: str) -> None:
    assert not [n for n in _collected(store, None) if "AtCap" in n]
    assert [n for n in _collected(store, "1") if "AtCap" in n]
