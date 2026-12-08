"""The rate bucket's PostgreSQL job must run whenever a file that changes its outcome changes: the engine, the state store, the
error mapping, the test and its fixtures, the database setup scripts and the migrations."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[6] / ".github" / "workflows" / "rate-bucket-pg.yml"

MUST_TRIGGER = [
    "backend/python/app/services/llm_gateway/rate_bucket.py",
    "backend/python/app/services/llm_gateway/rate_bucket_ops.py",
    "backend/python/app/services/pg_state.py",
    "backend/python/app/services/pg_runtime.py",
    "backend/python/app/core/db/errors.py",
    "backend/python/tests/integration/pg_runtime/conftest.py",
    "backend/python/tests/integration/pg_runtime/test_rate_bucket_pg.py",
    "backend/python/tests/integration/org_context_enforced.py",
    "backend/python/tests/support/rate_bucket_clock.py",
    "backend/python/tests/support/raw_pg_state.py",
    "backend/python/tests/support/require_service.py",
    "backend/db/requirements.lock",
    "backend/db/migrations/0001_init.sql",
    "scripts/assert_no_skips.py",
    "scripts/ensure_pg_cluster.sh",
    "scripts/prepare_pg_test_db.sh",
    ".github/workflows/rate-bucket-pg.yml",
]


def _glob(pattern: str) -> re.Pattern[str]:
    """A GitHub path filter pattern as a regular expression: ``**`` crosses folders, ``*`` and ``?`` stay in one."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out)


def _paths() -> list[str]:
    doc = yaml.safe_load(WORKFLOW.read_text())
    return doc[True]["pull_request"]["paths"]  # PyYAML reads the key ``on`` as True


@pytest.mark.parametrize("changed", MUST_TRIGGER)
def test_the_job_runs_when_this_file_changes(changed: str) -> None:
    assert any(_glob(p).fullmatch(changed) for p in _paths()), changed


def test_the_job_does_not_run_for_unrelated_files() -> None:
    """control: the filter is a filter (a file nothing here uses does not trigger it)."""
    assert not any(_glob(p).fullmatch("backend/python/app/services/other_service.py") for p in _paths())

