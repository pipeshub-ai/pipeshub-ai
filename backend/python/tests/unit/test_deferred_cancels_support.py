"""The deferred-cancel wait (tests/support/deferred_cancels.py)."""

from __future__ import annotations

import asyncio
import logging

import pytest

from tests.support.deferred_cancels import cancel_and_wait, deferred_cancels

pytestmark = pytest.mark.asyncio

_KIT = logging.getLogger("app.connectors.core.attributes.kit")


async def test_only_the_deferred_cancel_event_of_the_kit_logger_sets_it() -> None:
    with deferred_cancels() as seen:
        _KIT.debug("attributes.adapter.restricted_unconfirmed")
        logging.getLogger("elsewhere").warning("attributes.cleanup.cancel_deferred")
        assert not seen.is_set()
        _KIT.debug("attributes.cleanup.cancel_deferred")
        assert seen.is_set()


async def test_the_logger_is_left_as_it_was_after_an_error_inside() -> None:
    _KIT.setLevel(logging.WARNING)
    handlers = list(_KIT.handlers)
    try:
        with pytest.raises(RuntimeError, match="inside"), deferred_cancels():
            assert _KIT.level == logging.DEBUG
            raise RuntimeError("inside")
        assert _KIT.level == logging.WARNING
        assert _KIT.handlers == handlers
    finally:
        _KIT.setLevel(logging.NOTSET)


async def test_cancel_and_wait_returns_once_the_cancel_was_deferred() -> None:
    from app.connectors.core.attributes.kit import finish_despite_cancel

    entered, release = asyncio.Event(), asyncio.Event()

    async def work() -> None:
        entered.set()
        await release.wait()

    with deferred_cancels() as seen:
        run = asyncio.ensure_future(finish_despite_cancel(work()))
        await asyncio.wait_for(entered.wait(), timeout=5)
        await cancel_and_wait(run, seen)
        assert not run.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await run
