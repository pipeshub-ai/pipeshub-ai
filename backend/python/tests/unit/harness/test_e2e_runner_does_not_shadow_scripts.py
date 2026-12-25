"""The options-matrix runner's tests must not leave its ``scripts.py`` where ``scripts.<name>`` imports find it (R59-3).

``integration-tests/harness/e2e/scripts.py`` is a module; ``backend/python/scripts`` is a namespace package. Whichever loaded first
used to win ``sys.modules["scripts"]``, so a test importing ``scripts.<name>`` failed in any run that also collected the runner's tests
(the Docker security lane collects all of ``tests/unit``), in one order or the other. Every test file that imports the runner is in the
orders below; a new one belongs there too, and must import it through ``e2e_isolation.e2e_on_path``.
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
MCPE2E = str(HERE / "test_mcpe2e_runner.py")
SIGNIN = str(HERE / "test_stack_signin.py")
PW113 = str(HERE / "assembly" / "test_qafinal_pw113_sub_agent_tools.py")
SMOKE_STATE = str(HERE / "test_testinfra_smoke_state.py")
SPENDCONT = str(HERE / "test_spendcont_smoke.py")
PROBE = '''
from importlib.util import find_spec

def test_the_backend_scripts_package_is_found():
    assert find_spec("scripts.refresh_model_catalog") is not None
'''


# These import the runner inside a test too, so every test of theirs runs, before and after the probe's.
IMPORT_IN_A_TEST = [("qa6", "st1", "probe"), ("probe", "qa6", "st1"), ("st1", "probe", "qa6"), ("pw113", "probe")]
# These import it only when pytest loads the file, which happens before any test runs, so only the probe has to run after it, and
# one run loads them all: starting pytest is most of what an order costs. Their own tests run in the harness shard.
IMPORT_ON_LOAD = [("mcpe2e", "signin", "smoke_state", "spendcont", "probe")]
ORDERS = IMPORT_IN_A_TEST + IMPORT_ON_LOAD


@pytest.mark.parametrize("order", ORDERS, ids="-".join)
def test_a_scripts_import_works_whichever_order_the_runner_tests_are_collected(order, tmp_path: Path) -> None:
    probe = tmp_path / "test_probe_scripts_import.py"
    probe.write_text(PROBE)
    files = {"qa6": QA6, "st1": ST1, "mcpe2e": MCPE2E, "signin": SIGNIN, "pw113": PW113, "smoke_state": SMOKE_STATE, "spendcont": SPENDCONT, "probe": str(probe)}
    only_the_probe = ["-k", "test_the_backend_scripts_package_is_found"] if order in IMPORT_ON_LOAD else []
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:xdist", "-q", "-c", str(PYTHON / "pytest.ini"), "--rootdir", str(PYTHON), "--confcutdir", str(PYTHON),
         "--timeout=300", *only_the_probe, *(files[name] for name in order)],
        cwd=PYTHON, capture_output=True, text=True, timeout=600, check=False,
    )
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-1000:]
