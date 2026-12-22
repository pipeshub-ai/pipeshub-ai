"""What a parse cut by the parsing service costs the record, through the real consumer and the real client.

An unmarked cut (the connection dropped with no word, as when a file kills the pod) spends an attempt and is never sent
again; a cut the service marked as its own stopping is sent again once and spends none. Both are bounded.
"""
from __future__ import annotations

import httpx
import pytest

from tests.support.parse_deliveries import bare_503, drive, marked, ok

DROPPED = httpx.RemoteProtocolError("Server disconnected without sending a response.")


@pytest.mark.asyncio
async def test_a_file_that_kills_the_service_fails_after_bounded_attempts() -> None:
    out = await drive([[DROPPED]])
    assert out["failed"] and not out["indexed"]
    # MAX_DELIVERY_ATTEMPTS (3) parses, one send each: a drop is not sent again.
    assert out["sends"] == [1, 1, 1], out
    assert out["breaker_failures"] == 0 and not out["breaker_open"]


@pytest.mark.asyncio
async def test_a_parse_cut_by_the_service_stopping_costs_no_attempt() -> None:
    out = await drive([[marked(), bare_503(), ok()]])
    assert out["indexed"] and not out["failed"]
    assert out["deliveries"] == 1 and out["counted_nacks"] == 0
    assert out["breaker_failures"] == 0


@pytest.mark.asyncio
async def test_a_file_whose_service_keeps_stopping_is_bounded() -> None:
    # Variant 1: every delivery is marked, then the re-send is dropped with no word: the attempt is spent.
    out = await drive([[marked(), DROPPED]])
    assert out["failed"], out
    assert out["sends"] == [2, 2, 2], "2 sends per call, and one call per allowed attempt"
    # Variant 2: marked, then two bare 503s: counted, 3 sends in the call.
    out = await drive([[marked(), bare_503(), bare_503()]])
    assert out["failed"], out
    assert out["sends"] == [3, 3, 3]
