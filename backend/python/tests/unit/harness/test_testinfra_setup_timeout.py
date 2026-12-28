"""The per-test timeout measures the test, not the cold imports an autouse fixture pays for the first test of a process.

pytest-timeout counted fixture setup, so the first test in each xdist worker carried every app import the autouse
fixtures did (10-30 s on a busy host) and could fail ``ERROR at setup`` with an import stack, whatever the test was.

* ``pytest.ini`` sets ``timeout_func_only``: the limit covers the test call. Setup and teardown get their own
  deadline (``FixtureDeadline`` in ``tests/support/timeout_backstop.py``, 120 s or the test's own limit if longer), so
  a hung fixture still fails its test and a slow cold import does not.
* A fixture that only resets a module's state touches the module only when a test already imported it: a module not
  imported holds no state, and importing it would put the import on that test's clock.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

PYTEST_INI = Path(__file__).resolve().parents[3] / "pytest.ini"
UNIT_CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"

BACKSTOP = Path(__file__).resolve().parents[2] / "support" / "timeout_backstop.py"
# The child run gets the repo's pytest.ini and the two plugins tests/conftest.py registers, loaded by path.
CONFTEST = f"""
import importlib.util

spec = importlib.util.spec_from_file_location("timeout_backstop", {str(BACKSTOP)!r})
backstop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backstop)


def pytest_configure(config):
    config.pluginmanager.register(backstop.TimeoutBackstop(), "pxh-timeout-backstop")
    config.pluginmanager.register(backstop.FixtureDeadline(), "pxh-fixture-deadline")
"""
SETUP = "@pytest.fixture(autouse=True)\ndef _f():\n    time.sleep({s})\n"
TEARDOWN = "@pytest.fixture(autouse=True)\ndef _f():\n    yield\n    time.sleep({s})\n"
ASYNC_SETUP = "@pytest_asyncio.fixture(autouse=True)\nasync def _f():\n    await asyncio.sleep({s})\n"


def _child(tmp_path: Path, fixture: str, deadline_s: int) -> subprocess.CompletedProcess[str]:
    (tmp_path / "conftest.py").write_text(CONFTEST)
    (tmp_path / "test_child.py").write_text(f"import asyncio\nimport time\n\nimport pytest\nimport pytest_asyncio\n\n\n{fixture}\n\ndef test_quick():\n    assert True\n")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(PYTEST_INI), "--rootdir", str(tmp_path), "-p", "no:cacheprovider",
         "-p", "no:xdist", "--timeout=1", str(tmp_path / "test_child.py")],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PXH_FIXTURE_DEADLINE_S": str(deadline_s), "PXH_TIMEOUT_GRACE_S": "5"},
    )


@pytest.mark.timeout(150)  # a child pytest: its own start-up is a cold import too
def test_testinfra_a_slow_fixture_is_not_on_the_tests_clock(tmp_path: Path) -> None:
    done = _child(tmp_path, SETUP.format(s=3), deadline_s=30)
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.timeout(150)
@pytest.mark.parametrize("fixture", [SETUP, TEARDOWN, ASYNC_SETUP], ids=["setup", "teardown", "async-setup"])
def test_testinfra_a_hung_fixture_fails_its_test_at_the_fixture_deadline(tmp_path: Path, fixture: str) -> None:
    done = _child(tmp_path, fixture.format(s=10**6), deadline_s=2)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "Timeout (>2.0s) from pytest-timeout" in done.stdout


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
