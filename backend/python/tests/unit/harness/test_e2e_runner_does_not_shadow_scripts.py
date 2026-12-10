"""The options-matrix runner's tests must not leave its ``scripts.py`` where ``scripts.<name>`` imports find it (R59-3).

``integration-tests/harness/e2e/scripts.py`` is a module; ``backend/python/scripts`` is a namespace package. Whichever loaded first
used to win ``sys.modules["scripts"]``, so a test importing ``scripts.<name>`` failed in any run that also collected the runner's tests
(the Docker security lane collects all of ``tests/unit``), in one order or the other.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PYTHON = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
QA6 = str(HERE / "test_qa6_runner.py")
ST1 = str(HERE / "test_qafinal_st1_rows.py")
PROBE = '''
from importlib.util import find_spec

def test_the_backend_scripts_package_is_found():
    assert find_spec("scripts.refresh_model_catalog") is not None
'''


@pytest.mark.parametrize("order", [("qa6", "st1", "probe"), ("probe", "qa6", "st1"), ("st1", "probe", "qa6")])
def test_a_scripts_import_works_whichever_order_the_runner_tests_are_collected(order, tmp_path: Path) -> None:
    probe = tmp_path / "test_probe_scripts_import.py"
    probe.write_text(PROBE)
    files = {"qa6": QA6, "st1": ST1, "probe": str(probe)}
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:xdist", "-q", "--rootdir", str(PYTHON), "--confcutdir", str(PYTHON),
         "--timeout=300", *(files[name] for name in order)],
        cwd=PYTHON, capture_output=True, text=True, timeout=600, check=False,
    )
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-1000:]
