"""The membership token is opened at the mint of a first-index vrid, before anything names it, and by no other run.

Driven through ``EventProcessor.on_event`` with spies: the refused mark is read (an absent one is seeded), then the token is opened, and
only then does the first write that names the vrid happen. Runs that are not a first index (a stored vrid, a marker, a reindex, an
update, a twin, a resume) open nothing; with the skip off nothing is read or opened at all."""

# ruff: noqa: ANN202, ANN401
from __future__ import annotations

import contextlib
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.modules.indexing.embed_resume import (
    current_attempt,
    end_attempt,
    fresh_vrid_token,
    is_fresh_vrid,
)
from app.services.vector_db import membership_seq as seq
from tests.support.membership_seq import InMemoryMarkGraph, RecordingCounter
from tests.unit.events.test_events import DedupDecision, _drain
from tests.unit.events.test_events_resume import VRID, _marker, _setup

NO_MARKER = dict.fromkeys(_marker(), None)


@pytest.fixture(autouse=True)
def _no_attempt():
    end_attempt()
    yield
    end_attempt()


class Spied:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, skip: bool = True) -> None:
        if skip:
            monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "on")
        else:
            monkeypatch.delenv(seq.ENV_RESYNC_SKIP, raising=False)
        self.order: list[str] = []
        self.vrid: str | None = None
        self.marks = InMemoryMarkGraph()
        seq.set_refused_mark_writer(self.marks)  # type: ignore[arg-type]
        order = self.order
        real_get, real_put = self.marks.get_document, self.marks.batch_upsert_nodes

        async def get_document(*a: Any, **k: Any) -> Any:
            order.append("mark_read")
            return await real_get(*a, **k)

        async def put(*a: Any, **k: Any) -> Any:
            order.append("mark_seed")
            return await real_put(*a, **k)

        self.marks.get_document = get_document  # type: ignore[method-assign]
        self.marks.batch_upsert_nodes = put  # type: ignore[method-assign]
        self.store = seq.membership_seq()
        real_open = self.store.open_token

        async def open_token(vrid: str) -> str | None:
            order.append("open")
            self.vrid = vrid
            return await real_open(vrid)

        self.store.open_token = open_token  # type: ignore[method-assign]
        self.outcomes = RecordingCounter()
        monkeypatch.setattr(seq, "membership_resync", self.outcomes)

    def watch_writes(self, ep: Any, gp: Any) -> None:
        """The first call of the event processor or the graph whose arguments name the vrid the token was opened for is a 'write'."""
        order = self.order

        def spy(target: Any, name: str) -> None:
            real = getattr(target, name)

            async def wrapper(*a: Any, **k: Any) -> Any:
                text = repr((a, k))
                if self.vrid is not None and self.vrid in text and "write" not in order:
                    order.append("write")
                return await real(*a, **k)

            setattr(target, name, wrapper)

        spy(ep, "update_record_fields")
        spy(gp, "update_node")


async def _run(node: dict[str, Any], spied: Spied, *, event_type: str = "newRecord", event_vrid: bool = True) -> tuple[Any, Any]:
    ep, _processor, gp, event = _setup(node, event_type=event_type)
    if not event_vrid:
        event["payload"].pop("virtualRecordId", None)
    spied.watch_writes(ep, gp)
    await _drain(ep.on_event(event))
    return ep, gp


@pytest.mark.asyncio
async def test_the_mark_is_read_then_the_token_opened_then_the_first_write(monkeypatch: pytest.MonkeyPatch) -> None:
    spied = Spied(monkeypatch)
    await _run({"virtualRecordId": None, **NO_MARKER}, spied, event_vrid=False)
    assert spied.order[:4] == ["mark_read", "mark_seed", "open", "write"], spied.order


@pytest.mark.asyncio
async def test_an_absent_mark_is_seeded_and_the_attempt_holds_both_values(monkeypatch: pytest.MonkeyPatch) -> None:
    spied = Spied(monkeypatch)
    await _run({"virtualRecordId": None, **NO_MARKER}, spied, event_vrid=False)
    attempt = current_attempt()
    held = fresh_vrid_token(attempt.vrid)
    assert held is not None and held[0].startswith("b:")
    assert held[1] == await seq.refused_mark(), "the value held is the seeded mark, never None"


@pytest.mark.asyncio
async def test_an_existing_mark_is_not_seeded_over(monkeypatch: pytest.MonkeyPatch) -> None:
    spied = Spied(monkeypatch)
    spied.marks.docs[("syncPoints", seq.REFUSED_MARK_ID)] = {"id": seq.REFUSED_MARK_ID, "mark": "m-existing"}
    await _run({"virtualRecordId": None, **NO_MARKER}, spied, event_vrid=False)
    assert "mark_seed" not in spied.order
    assert fresh_vrid_token(current_attempt().vrid) == (spied.store.keys[current_attempt().vrid], "m-existing")  # type: ignore[attr-defined]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("node", "kwargs"),
    [
        ({"virtualRecordId": VRID, **NO_MARKER}, {}),
        ({"virtualRecordId": None, **NO_MARKER}, {"event_vrid": True}),
        ({"virtualRecordId": None}, {"event_vrid": False}),
        ({"virtualRecordId": VRID, **NO_MARKER}, {"event_type": "reindexRecord"}),
        ({"virtualRecordId": VRID, **NO_MARKER}, {"event_type": "updateRecord"}),
        ({"virtualRecordId": VRID, **_marker()}, {}),
    ],
    ids=["stored-vrid", "event-vrid", "marker", "reindex", "update", "resume"],
)
async def test_a_run_that_is_not_a_first_index_opens_nothing(monkeypatch: pytest.MonkeyPatch, node: dict[str, Any], kwargs: dict[str, Any]) -> None:
    spied = Spied(monkeypatch)
    await _run(node, spied, **kwargs)
    assert "open" not in spied.order and "mark_read" not in spied.order
    assert fresh_vrid_token(current_attempt().vrid) is None


@pytest.mark.asyncio
async def test_a_twin_attached_vrid_opens_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    spied = Spied(monkeypatch)
    ep, _p, gp, event = _setup({"virtualRecordId": None, **NO_MARKER}, event_type="newRecord")
    event["payload"].pop("virtualRecordId", None)
    ep._check_duplicate_by_md5 = AsyncMock(return_value=DedupDecision(virtual_record_id="vr-twin"))
    await _drain(ep.on_event(event))
    assert "open" not in spied.order


@pytest.mark.asyncio
async def test_with_the_skip_off_nothing_is_read_or_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    spied = Spied(monkeypatch, skip=False)
    await _run({"virtualRecordId": None, **NO_MARKER}, spied, event_vrid=False)
    assert "open" not in spied.order and "mark_read" not in spied.order
    assert is_fresh_vrid(current_attempt().vrid), "the fresh mark itself does not depend on the skip"
    assert fresh_vrid_token(current_attempt().vrid) is None


@pytest.mark.asyncio
async def test_a_deferred_run_opens_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    spied = Spied(monkeypatch)
    assert await seq.open_first_index_token("v1", deferred=True) is None
    assert spied.order == [] and spied.outcomes.count("deferred") == 1


@pytest.mark.asyncio
async def test_a_store_that_cannot_open_leaves_the_run_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    spied = Spied(monkeypatch)
    spied.store.fail_open = True  # type: ignore[attr-defined]
    await _run({"virtualRecordId": None, **NO_MARKER}, spied, event_vrid=False)
    assert is_fresh_vrid(current_attempt().vrid)
    assert fresh_vrid_token(current_attempt().vrid) is None
    assert spied.outcomes.count("not_opened") == 1


def test_a_fresh_mark_without_a_token_drops_the_token_of_an_earlier_one() -> None:
    from app.modules.indexing.embed_resume import mark_fresh_vrid

    mark_fresh_vrid("vr-x", token="b:t", mark="m")
    assert fresh_vrid_token("vr-x") == ("b:t", "m")
    mark_fresh_vrid("vr-x")
    assert fresh_vrid_token("vr-x") is None
    mark_fresh_vrid("vr-x", token="b:t", mark="m")
    assert fresh_vrid_token("vr-y") is None, "the token names only the vrid it was opened for"
    end_attempt()
    assert fresh_vrid_token("vr-x") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("late_check", "deferred"), [(True, True), (False, False)])
async def test_a_pdf_whose_page_count_is_measured_late_is_a_deferred_run_and_opens_nothing(
    monkeypatch: pytest.MonkeyPatch, late_check: bool, deferred: bool
) -> None:
    """The run is deferred when the page limit has a late check to make for a PDF route; ``on_event`` must say so to the helper."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.config.constants.arangodb import MimeTypes

    spied = Spied(monkeypatch)
    calls: list[dict] = []
    real = seq.open_first_index_token

    async def open_first(vrid: str, *, deferred: bool = False) -> Any:
        calls.append({"deferred": deferred})
        return await real(vrid, deferred=deferred)

    monkeypatch.setattr(seq, "open_first_index_token", open_first)
    ep, _p, gp, event = _setup({"virtualRecordId": None, **NO_MARKER}, mime=MimeTypes.PDF.value)
    event["payload"].pop("virtualRecordId", None)
    ep._gate_page_limit = AsyncMock(return_value=SimpleNamespace(
        settled=False, md5=None, skip_over_limit_twins=False, late_check=AsyncMock(return_value=False) if late_check else None, inspected=None,
    ))
    with contextlib.suppress(Exception):  # what follows the mint is not under test
        await _drain(ep.on_event(event))
    assert calls and calls[0]["deferred"] is deferred, calls
    if deferred:
        assert "open" not in spied.order
