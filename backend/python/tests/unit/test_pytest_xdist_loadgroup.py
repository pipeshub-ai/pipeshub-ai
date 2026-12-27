"""The locked pytest and pytest-xdist must still honour ``xdist_group`` under ``--dist loadgroup``.

The graph_db real-backend files share fixed keys and carry ``xdist_group`` so they stay on one worker under
``--dist loadgroup``. xdist turns the mark into a ``nodeid@group`` suffix by writing a private pytest attribute,
so a pytest release can drop every group with no error. pytest 9.2 did that to pytest-xdist 3.8; 3.9.0 fixes it
(pytest-xdist #1386). 3.9 hands the groups to the scheduler apart from the node ids, so the test checks where the
tests ran, not the ``@group`` suffix: two workers, every grouped test on one of them.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

pytest.importorskip("xdist")

_TESTS = "import pytest\n\n\n" + "".join(
    f"@pytest.mark.xdist_group('serial')\ndef test_{i}():\n    pass\n\n\n" for i in range(6)
)

_RESULT_LINE = re.compile(r"^\[(gw\d+)\] \[\s*\d+%\] PASSED (\S+)", re.MULTILINE)


def test_xdist_group_mark_reaches_the_loadgroup_scheduler(tmp_path: Path) -> None:
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers =\n    xdist_group(name): one worker\n")
    (tmp_path / "test_grouped.py").write_text(_TESTS)
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"

    run = subprocess.run(
        [
            sys.executable, "-m", "pytest",
            "-p", "xdist", "-p", "no:cacheprovider", "--color=no",
            "-n", "2", "--dist", "loadgroup", "-v",
            "-c", str(tmp_path / "pytest.ini"), "--rootdir", str(tmp_path),
            str(tmp_path),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert run.returncode == 0, run.stdout + run.stderr
    results = _RESULT_LINE.findall(run.stdout)
    assert len(results) == 6, run.stdout
    workers = {worker for worker, _ in results}
    assert len(workers) == 1, f"--dist loadgroup split one xdist_group across workers:\n{run.stdout}"
