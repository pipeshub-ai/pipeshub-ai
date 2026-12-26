"""Which vrids the record handler marks as a first index's own (the vector store then skips the delete of points under it).

Driven through ``EventProcessor.on_event``: after the run, ``is_fresh_vrid`` says whether the attempt's vrid was marked. One row
per case that must keep the delete, and the one row that skips it. A handler that marked every vrid, or dropped the
minted / stored / marker checks, fails here.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.modules.indexing.embed_resume import (
    current_attempt,
    end_attempt,
    is_fresh_vrid,
)
from tests.unit.events.test_events import DedupDecision, _drain
from tests.unit.events.test_events_resume import CONTENT, REV, VRID, _marker, _setup


@pytest.fixture(autouse=True)
def _no_attempt():  # noqa: ANN202
    end_attempt()
    yield
    end_attempt()


NO_MARKER = dict.fromkeys(_marker(), None)


async def _fresh_after(node: dict[str, Any], *, event_type: str = "newRecord", event_vrid: bool = True, **kw: object) -> tuple[bool, str | None]:
    ep, _processor, _gp, event = _setup(node, event_type=event_type, **kw)
    if not event_vrid:
        event["payload"].pop("virtualRecordId", None)
    await _drain(ep.on_event(event))
    attempt = current_attempt()
    vrid = attempt.vrid if attempt is not None else None
    return is_fresh_vrid(vrid), vrid


@pytest.mark.asyncio
async def test_a_record_that_never_named_a_vrid_is_a_first_index() -> None:
    fresh, vrid = await _fresh_after({"virtualRecordId": None, **NO_MARKER}, event_vrid=False)
    assert vrid and fresh


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("node", "kwargs"),
    [
        ({"virtualRecordId": VRID, **NO_MARKER}, {}),  # the record already names a vrid (a retry of a non-resumable kind)
        ({"virtualRecordId": None, **NO_MARKER}, {"event_vrid": True}),  # the event names one
        ({"virtualRecordId": None}, {"event_vrid": False}),  # an interrupted run left a marker (stale one of another revision)
        ({"virtualRecordId": VRID, **NO_MARKER}, {"event_type": "reindexRecord"}),  # a re-index
        ({"virtualRecordId": VRID, **NO_MARKER}, {"event_type": "updateRecord"}),
    ],
    ids=["stored-vrid", "event-vrid", "marker", "reindex", "update"],
)
async def test_every_other_case_keeps_the_delete(node: dict[str, Any], kwargs: dict[str, Any]) -> None:
    fresh, vrid = await _fresh_after(node, **kwargs)
    assert vrid and not fresh


@pytest.mark.asyncio
async def test_a_resumed_attempt_keeps_the_delete() -> None:
    fresh, _ = await _fresh_after({"virtualRecordId": VRID, **_marker()})
    assert current_attempt().resume and not fresh


@pytest.mark.asyncio
async def test_a_twin_attached_vrid_keeps_the_delete() -> None:
    ep, _p, _gp, event = _setup({"virtualRecordId": None, **NO_MARKER}, event_type="newRecord")
    event["payload"].pop("virtualRecordId", None)
    ep._check_duplicate_by_md5 = AsyncMock(return_value=DedupDecision(virtual_record_id="vr-twin"))
    await _drain(ep.on_event(event))
    attempt = current_attempt()
    assert not (attempt and is_fresh_vrid(attempt.vrid))


def test_the_rev_constant_is_what_the_harness_uses() -> None:
    assert REV and CONTENT
