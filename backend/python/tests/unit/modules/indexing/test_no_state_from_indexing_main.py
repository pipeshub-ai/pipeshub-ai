"""Running the indexing service's start-up in one test must leave nothing bound for the next one.

``tests/unit/test_indexing_main.py`` runs the start-up, which binds the virtual record lease manager on ``VectorStore``. CI shards
per file, which hid the leftover: with the two files in one process, the guard found a lease manager that was not there.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
FIRST = "tests/unit/test_indexing_main.py"
SECOND = "tests/unit/modules/indexing/test_stored_content_cleanup.py"


# A new process imports the whole indexing service: 30 to 58 s on the CI runners, too near the 60 s they give a unit test.
@pytest.mark.timeout(300)
def test_the_cleanup_tests_pass_after_the_indexing_main_tests_in_one_process() -> None:
    run = subprocess.run(
        [sys.executable, "-m", "pytest", FIRST, SECOND, "-q", "-n", "0", "-p", "no:randomly", "-p", "no:cacheprovider", "--no-cov"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-1000:]
