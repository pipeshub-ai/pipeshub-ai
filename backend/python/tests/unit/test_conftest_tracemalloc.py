"""tests/conftest.py stops tracing that a test left on: a memory test that timed out must not slow its worker's later tests.

The two tests run in file order on one worker (``--dist loadfile``)."""

import tracemalloc

import pytest

# Tracing that was on before any test (PYTHONTRACEMALLOC) is left on by design, so there is nothing to check.
pytestmark = pytest.mark.skipif(tracemalloc.is_tracing(), reason="tracemalloc was on before the tests started")


def test_a_test_that_leaves_tracing_on() -> None:
    tracemalloc.start()
    assert tracemalloc.is_tracing()


def test_the_next_test_starts_with_tracing_off() -> None:
    assert not tracemalloc.is_tracing()
