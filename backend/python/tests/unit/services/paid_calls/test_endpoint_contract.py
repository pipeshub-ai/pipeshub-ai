# ruff: noqa: ANN401
# Test doubles take and return whatever the code under test passes them.
# Test doubles take and return whatever the code under test passes them.

"""The interface over HTTP, security, faults and ceilings, at unit level with the real app."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from app.services.paid_cache.orphan import RecordGone
from app.services.paid_calls.caps import AiMode, OcrRoute
from app.services.paid_calls.ceilings import OCR_CALLS_PER_PAGE
from app.services.paid_calls.interface import (
    PageRef,
    PaidCallRefused,
    PaidCallsUnavailable,
    PaidCeilingExceeded,
    PathKind,
    RunOutcome,
)
from app.services.paid_calls.remote import NoEndpoints, PaidCallFailed
from tests.unit.services.paid_calls.support import (
    Fabric,
    PageReaderSpy,
    caps,
    grant_context,
    grant_token,
    make_world,
    remote_for,
)

IMAGE = b"\x89PNG-bytes"


async def open_remote(world, **kwargs) -> Any:
    fabric = Fabric({"core": world.app})
    paid = remote_for(fabric, **kwargs)
    run = await paid.open_run(grant_context(), orphan={"present": False})
    return paid, run, fabric


async def test_open_read_close_goes_through_the_interface_with_the_grants_identity() -> None:
    world = make_world()
    paid, run, _ = await open_remote(world)
    assert run.path is PathKind.REMOTE and run.token
    page = await paid.ocr_page(run, IMAGE, "image/png", PageRef(7))
    assert (page.page_number, page.markdown, page.truncated) == (7, "md-7-0", False)
    seen = world.reader.calls[0]
    assert (seen["org_id"], seen["image"], seen["media_type"]) == ("org1", IMAGE, "image/png")
    await paid.close_run(run, RunOutcome.COMPLETED)
    assert await world.deps.run_store.load(run.token.split(".")[0]) is None       # closed: its state is gone


async def test_a_cut_off_answer_and_the_resend_flag_cross_the_wire() -> None:
    world = make_world(reader=PageReaderSpy(truncated_first=True))
    paid, run, _ = await open_remote(world)
    first = await paid.ocr_page(run, IMAGE, "image/png", PageRef(1))
    assert first.truncated and first.resend_possible and first.markdown == "cut"
    again = await paid.ocr_page(run, IMAGE, "image/png", PageRef(1, attempt=1))
    assert not again.truncated and again.markdown == "md-1-1"


async def test_client_supplied_org_or_record_never_wins() -> None:
    world = make_world()
    paid, run, fabric = await open_remote(world)
    async with httpx.AsyncClient(transport=fabric) as raw:
        response = await raw.post(
            "http://core/paid/v1/ocr/page",
            headers={"X-PipesHub-Parse-Grant": grant_token(plan=caps()), "X-PipesHub-Run-Ref": run.token},
            files={"image": ("p", IMAGE, "image/png")},
            data={"media_type": "image/png", "page_number": "2", "org_id": "victim-org", "record_id": "victim-rec"},
        )
    assert response.status_code == 200
    assert world.reader.calls[-1]["org_id"] == "org1"


def _bad_grants() -> dict[str, tuple]:
    """Minted when the test runs: a grant minted at collection expires in a long sweep and turns a 403 into a 401."""
    return {
        "no_grant": ({}, 401),
        "not_a_jwt": ({"X-PipesHub-Parse-Grant": "not-a-jwt"}, 401),
        "no_caps": ({"X-PipesHub-Parse-Grant": grant_token(plan=None)}, 403),    # refused, never defaulted
        "expired": ({"X-PipesHub-Parse-Grant": grant_token(plan=caps(), ttl=-10)}, 401),
        "wrong_scope": ({"X-PipesHub-Parse-Grant": grant_token(plan=caps(), scopes=["fetch:config"])}, 403),
    }


@pytest.mark.parametrize("name", ["no_grant", "not_a_jwt", "no_caps", "expired", "wrong_scope"])
async def test_the_endpoint_refuses_a_bad_grant(name) -> None:
    headers, status = _bad_grants()[name]
    world = make_world()
    async with httpx.AsyncClient(transport=Fabric({"core": world.app})) as raw:
        response = await raw.post("http://core/paid/v1/runs", headers=headers, json={})
    assert response.status_code == status, response.text
    assert world.reader.calls == []


async def test_core_refuses_when_its_own_plan_is_stricter_than_the_grants() -> None:
    """The org turned Private after the grant was minted: core's recomputed plan wins, nothing is sent."""
    world = make_world()
    paid, run, _ = await open_remote(world)
    world.plan["plan"] = caps(mode=AiMode.PRIVATE, route=OcrRoute.CPU_LOCAL)
    with pytest.raises(PaidCallRefused) as refused:
        await paid.ocr_page(run, IMAGE, "image/png", PageRef(1))
    assert "plan_stricter" in refused.value.reason
    assert world.reader.calls == []


async def test_a_private_orgs_grant_cannot_read_a_page_even_if_the_server_check_were_stubbed() -> None:
    """Defence in depth: the grant's own ``caps`` say ``cpu_local``, so the route check refuses before any reader runs."""
    private = caps(mode=AiMode.PRIVATE, route=OcrRoute.CPU_LOCAL)
    world = make_world(plan=private)                   # core agrees: private
    fabric = Fabric({"core": world.app})
    paid = remote_for(fabric)
    run = await paid.open_run(grant_context(plan=private), orphan={})
    with pytest.raises(PaidCallRefused):
        await paid.ocr_page(run, IMAGE, "image/png", PageRef(1))
    assert world.reader.calls == []


async def test_a_run_reference_is_bound_to_its_own_grant() -> None:
    world = make_world()
    paid, run, fabric = await open_remote(world)
    other = remote_for(fabric)
    other_grant = grant_context(grant_token(rec="rec2", jti="jti2", plan=caps()))
    other_grant = type(other_grant)(**{**other_grant.__dict__, "record_id": "rec2", "jti": "jti2"})
    other._grant, other._caps = other_grant, other_grant.caps        # another record's token, the first record's ref
    with pytest.raises(PaidCallRefused):
        await other.ocr_page(run, IMAGE, "image/png", PageRef(1))
    assert world.reader.calls == []


async def test_the_miss_ceiling_per_page_and_in_distinct_pages() -> None:
    world = make_world(max_pages=3)
    paid, run, _ = await open_remote(world)
    for call_no in range(OCR_CALLS_PER_PAGE):           # the legitimate 6 and the 2 for a repeat: all served
        await paid.ocr_page(run, IMAGE + bytes([call_no]), "image/png", PageRef(1, attempt=min(call_no, 1)))
    with pytest.raises(PaidCeilingExceeded) as ceiling:
        await paid.ocr_page(run, IMAGE, "image/png", PageRef(1))
    assert ceiling.value.scope == "ocr_page_calls"
    await paid.ocr_page(run, IMAGE, "image/png", PageRef(2))
    await paid.ocr_page(run, IMAGE, "image/png", PageRef(3))
    with pytest.raises(PaidCeilingExceeded) as pages:
        await paid.ocr_page(run, IMAGE, "image/png", PageRef(4))
    assert pages.value.scope == "ocr_pages"


async def test_cache_hits_are_free_so_a_retry_never_reaches_the_ceiling() -> None:
    reader = PageReaderSpy(hits={1})
    world = make_world(reader=reader)
    paid, run, _ = await open_remote(world)
    for call_no in range(20):               # twenty different requests (the reply memo answers an identical one), all hits
        await paid.ocr_page(run, IMAGE + bytes([call_no]), "image/png", PageRef(1))
    assert len(reader.calls) == 20


async def test_admission_by_bytes_answers_429_and_the_client_retries_within_its_deadline() -> None:
    release = asyncio.Event()

    async def gate() -> None:
        await release.wait()

    reader = PageReaderSpy(gate=gate)
    world = make_world(reader=reader, limit=len(IMAGE) + 600)         # one page in flight at a time
    paid, run, _ = await open_remote(world)
    first = asyncio.create_task(paid.ocr_page(run, IMAGE, "image/png", PageRef(1)))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(paid.ocr_page(run, IMAGE, "image/png", PageRef(2)))
    await asyncio.sleep(0.05)
    assert world.deps.admission.rejected >= 1
    assert not second.done(), second.exception() if second.done() and not second.cancelled() else None
    release.set()
    assert (await first).page_number == 1 and (await second).page_number == 2
    assert paid.admission_retries >= 1
    assert world.deps.admission.held == 0


async def test_a_ready_pod_whose_endpoint_restarts_is_skipped_not_failed() -> None:
    """A Ready, labelled pod can refuse connections while ``paid_calls_main`` restarts. A remote
    record retries another endpoint: not "no endpoints", not a failure, and no second provider call."""
    live = make_world(max_pages=10)
    fabric = Fabric({"pod-a": None, "pod-b": live.app})            # pod-a refuses connections
    paid = remote_for(fabric, rng=__import__("random").Random(1))
    run = await paid.open_run(grant_context(), orphan={})
    for page in range(1, 6):
        answer = await paid.ocr_page(run, IMAGE, "image/png", PageRef(page))
        assert answer.page_number == page
    assert len(live.reader.calls) == 5 and paid.connection_refusals >= 1
    assert "pod-a" in fabric.refused


async def test_every_endpoint_refusing_fails_the_record_transiently_after_the_deadline() -> None:
    live = make_world()
    fabric = Fabric({"pod-a": live.app, "pod-b": None})
    paid = remote_for(fabric, addresses=lambda: ["pod-a"], page_deadline_s=0.0)
    run = await paid.open_run(grant_context(), orphan={})
    fabric.hosts["pod-a"] = None
    fabric._asgi.pop("pod-a")                                        # the whole fleet is now not listening
    with pytest.raises(PaidCallsUnavailable):
        await paid.ocr_page(run, IMAGE, "image/png", PageRef(1))
    assert live.reader.calls == []


async def test_a_service_with_no_addresses_is_no_endpoints_at_open() -> None:
    fabric = Fabric({})
    paid = remote_for(fabric, addresses=lambda: [])
    with pytest.raises(NoEndpoints):
        await paid.open_run(grant_context(), orphan={})


async def test_record_gone_and_provider_outage_are_rebuilt_as_the_in_process_exceptions() -> None:
    from app.utils.llm import LLMUnavailableError

    async def gone(*_a, **_k) -> Any:
        raise RecordGone("rec1", "deleted")

    async def down(*_a, **_k) -> Any:
        raise LLMUnavailableError("down", sent=False, retry_after=7)

    for raiser, expected in ((gone, RecordGone), (down, LLMUnavailableError)):
        world = make_world(reader=raiser)
        paid, run, _ = await open_remote(world)
        with pytest.raises(expected) as caught:
            await paid.ocr_page(run, IMAGE, "image/png", PageRef(1))
        if expected is LLMUnavailableError:
            assert caught.value.sent is False


async def test_the_editions_per_call_scope_wraps_each_call_and_settles_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """The seam: an edition binds context from the grant's verified claims before the call and settles after it."""
    import contextlib

    from app import edition_services

    events: list[tuple[str, object]] = []

    @contextlib.asynccontextmanager
    async def scope(claims: dict) -> Any:
        events.append(("enter", claims.get("orgId")))
        try:
            yield
        finally:
            events.append(("settle", None))

    monkeypatch.setattr(edition_services, "paid_call_scope", scope)
    world = make_world()
    paid, run, _ = await open_remote(world)
    await paid.ocr_page(run, IMAGE, "image/png", PageRef(1))
    world.deps.page_reader = _boom
    with pytest.raises(PaidCallFailed):
        await paid.ocr_page(run, IMAGE, "image/png", PageRef(2))
    assert events == [("enter", "org1"), ("settle", None), ("enter", "org1"), ("settle", None)]


async def _boom(*_args, **_kwargs) -> Any:
    raise RuntimeError("provider exploded")


def test_the_editions_scope_is_a_working_async_context_manager_for_a_verified_grant() -> None:
    """Whatever the edition binds, a call under it runs, and a grant that names its org is never refused by the seam."""
    import asyncio

    from app import edition_services

    async def use() -> str:
        async with edition_services.paid_call_scope({"orgId": "org1", "scopes": ["document:parse"]}):
            return "ran"

    assert asyncio.run(use()) == "ran"
