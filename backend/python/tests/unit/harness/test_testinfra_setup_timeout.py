"""The per-test timeout measures the test, not the cold imports an autouse fixture pays for the first test of a process.

pytest-timeout counted fixture setup, so the first test in each xdist worker carried every app import the autouse
fixtures did (10-30 s on a busy host) and could fail ``ERROR at setup`` with an import stack, whatever the test was.

* ``pytest.ini`` sets ``timeout_func_only``: the limit covers the test call. A hung fixture is still caught by
  ``faulthandler_timeout`` and the job limit.
* A fixture that only resets a module's state touches the module only when a test already imported it: a module not
  imported holds no state, and importing it would put the import on that test's clock.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

PYTEST_INI = Path(__file__).resolve().parents[3] / "pytest.ini"
UNIT_CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"

SLOW_SETUP = """
import time

import pytest


@pytest.fixture(autouse=True)
def _cold_import():
    time.sleep(3)


def test_quick():
    assert True
"""


@pytest.mark.timeout(150)  # a child pytest: its own start-up is a cold import too
def test_testinfra_a_slow_fixture_setup_is_not_on_the_tests_clock(tmp_path: Path) -> None:
    (tmp_path / "test_slow_setup.py").write_text(SLOW_SETUP)
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(PYTEST_INI), "--rootdir", str(tmp_path), "-p", "no:cacheprovider",
         "-p", "no:xdist", "--timeout=1", str(tmp_path / "test_slow_setup.py")],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def _unit_conftest(config: pytest.Config) -> ModuleType:
    return next(
        p for p in config.pluginmanager.get_plugins()
        if isinstance(p, ModuleType) and getattr(p, "__file__", None) and Path(p.__file__).resolve() == UNIT_CONFTEST
    )


def test_testinfra_the_backfill_reset_does_not_import_the_indexing_service(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset = _unit_conftest(request.config)._fresh_waiting_backfill_state._get_wrapped_function()
    # None in sys.modules makes any import of it raise: the reset must not try.
    monkeypatch.setitem(sys.modules, "app.indexing_main", None)
    reset()


def test_testinfra_the_backfill_reset_clears_an_imported_indexing_service(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset = _unit_conftest(request.config)._fresh_waiting_backfill_state._get_wrapped_function()
    service = SimpleNamespace(_BACKFILL_STATES={"org-1": object()}, _BACKFILL_CLEAN_CYCLES={"org-1": 2})
    monkeypatch.setitem(sys.modules, "app.indexing_main", service)
    reset()
    assert (service._BACKFILL_STATES, service._BACKFILL_CLEAN_CYCLES) == ({}, {})
