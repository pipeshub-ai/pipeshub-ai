"""A test that binds a record and never unbinds it must not reach the next test: the fixture's reset before the test is what this pins.

The leak comes from a fixture requested *before* ``clean_graph_metrics``, so it is in the context when the fixture starts, as the
binding of an untidy test elsewhere in the worker would be. (A leak from a test that itself uses the fixture would be undone by the
fixture's teardown and prove nothing.)
"""
import asyncio
from collections.abc import Iterator

import pytest

from app.utils import graph_call_metrics as gcm
from tests.support.graph_call_overhead import clean_graph_metrics  # noqa: F401 (a fixture)
from tests.unit.utils._graph_call_client import FakeGraphClient


@pytest.fixture
def foreign_leak() -> Iterator[None]:
    # no unbind in the test, as an untidy test would; both context variables, so the fixture must reset each
    token = gcm.bind_counters(gcm.RecordGraphCounters("foreign-leak"))
    call = gcm.GraphCall("foreign", "foreign-leak", ())  # the constructor sets _CALL; its token is the one that restores the old value
    try:
        yield
    finally:
        gcm._CALL.reset(call._token)
        gcm._COUNTERS.reset(token)
        assert gcm._CALL.get() is None and gcm._COUNTERS.get() is None, "the fixture left a binding in the test's context"


def test_a_binding_left_by_an_earlier_test_is_not_seen(foreign_leak: None, clean_graph_metrics: None) -> None:  # noqa: F811
    assert gcm._COUNTERS.get() is None and gcm._CALL.get() is None

    async def one_call() -> None:
        async def ok() -> list:
            return []

        await FakeGraphClient(ok).run("RETURN 1", {})

    asyncio.run(one_call())
    assert gcm.snapshot()["background"]["calls"] == 1  # a call with no record bound is background, not the leaked record's
