# ruff: noqa: ANN401
# Test doubles take and return whatever the code under test passes them.
# Test doubles take and return whatever the code under test passes them.

"""The per-record path and the value rule (a legacy record reaches the gateway; nothing else does)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.services.paid_calls import paths
from app.services.paid_calls.caps import AiMode, OcrRoute, TablesPlan
from app.services.paid_calls.context import current_remote_record
from app.services.paid_calls.interface import PageRef, RunOutcome
from app.services.paid_calls.paths import open_remote_record, path_stats
from app.services.paid_calls.pod_mode import POD_MODE_ENV
from app.services.paid_calls.tripwire import (
    PaidCallOutsideCore,
    install_tripwire,
    uninstall_tripwire,
)
from tests.unit.services.paid_calls.support import Fabric, caps, make_world, remote_for

IMAGE = b"img"


def claims(plan=None, **extra) -> dict:
    base = {"orgId": "org1", "scopes": ["document:parse"], "rec": "rec1", "rev": "rev1", "jti": "j1", "user": "tok"}
    if plan is not False:
        base["caps"] = (plan or caps()).to_claim()
    return {**base, **extra}


@pytest.fixture(autouse=True)
def _fresh_counts() -> Any:
    paths._paths.clear()
    yield
    paths._paths.clear()


def core_mode(monkeypatch) -> None:
    monkeypatch.setenv(POD_MODE_ENV, "remotePaidCore")


async def opened(plan=None, *, fabric=None, token_claims=None) -> Any:
    world = make_world(plan=plan)
    fabric = fabric or Fabric({"core": world.app})
    from tests.unit.services.paid_calls.support import grant_token

    return world, await open_remote_record(
        token_claims or claims(plan), grant_token(plan=plan or caps()), refresh=False,
        refresh_token=None, stage_deadline_s=60.0, orphan={}, factory=lambda: remote_for(fabric),
    )


async def test_remote_legacy_is_the_default_and_changes_nothing(monkeypatch) -> None:
    monkeypatch.delenv(POD_MODE_ENV, raising=False)
    _, record = await opened()
    assert record is None and path_stats() == {}


async def test_a_scanned_pdf_with_a_valid_plan_opens_remote(monkeypatch) -> None:
    core_mode(monkeypatch)
    world, record = await opened()
    assert record is not None and path_stats() == {"remote:ok": 1}
    answer = await record.paid.ocr_page(record.run, IMAGE, "image/png", PageRef(1))
    assert answer.markdown == "md-1-0" and world.reader.calls[0]["org_id"] == "org1"
    await record.paid.close_run(record.run, RunOutcome.COMPLETED)


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"token_claims": claims(False)}, "legacy:grant:missing_caps"),   # an old issuer after a rollback
        ({"token_claims": claims(plan=None, caps={"mode": "cloud"})}, "legacy:grant:invalid_caps"),
    ],
)
async def test_records_that_cannot_go_remote_run_legacy_and_say_why(monkeypatch, kwargs, reason) -> None:
    core_mode(monkeypatch)
    _, record = await opened(**kwargs)
    assert record is None
    assert list(path_stats()) == [reason.replace("legacy:", "legacy:", 1)]


@pytest.mark.parametrize("plan", [caps(route=OcrRoute.AZURE_DI), caps(route=OcrRoute.GPU_LOCAL)])
async def test_an_ocr_route_core_does_not_serve_yet_keeps_every_record_legacy(monkeypatch, plan) -> None:
    """A text PDF can hold a textless page, so no record of such an org opens remote until core serves the route: no silent loss of the page and no permanent failure."""
    core_mode(monkeypatch)
    _, record = await opened(plan)
    assert record is None and next(iter(path_stats())).startswith("legacy:plan:")


@pytest.mark.parametrize(
    "plan",
    [caps(mode=AiMode.PRIVATE, route=OcrRoute.CPU_LOCAL), caps(route=OcrRoute.NONE), caps(route=OcrRoute.VLM),
     caps(route=OcrRoute.REFUSED, mode=AiMode.PRIVATE), caps(mode=AiMode.PRIVATE, route=OcrRoute.CPU_LOCAL, tables=TablesPlan.PLAIN)],
)
async def test_every_record_with_a_valid_plan_opens_remote_whether_or_not_it_pays_for_anything(monkeypatch, plan) -> None:
    """The plan decides, never the format and never a "no paid work" guess (a text file can hold a table)."""
    core_mode(monkeypatch)
    _, record = await opened(plan)
    assert record is not None and path_stats() == {"remote:ok": 1}


def test_the_interim_remote_formats_and_no_paid_work_shortcuts_are_gone() -> None:
    import inspect

    assert not hasattr(paths, "REMOTE_FORMATS")
    assert "fmt" not in inspect.signature(open_remote_record).parameters
    assert "no_paid_work" not in inspect.getsource(paths)


async def test_no_endpoints_makes_the_whole_record_legacy_never_a_split_record(monkeypatch) -> None:
    core_mode(monkeypatch)
    _, record = await opened(fabric=Fabric({}))
    assert record is None and path_stats() == {"legacy:no_endpoints": 1}


async def test_a_roll_decides_each_record_once_and_a_remote_record_never_falls_back(monkeypatch) -> None:
    """Records arrive while the Service has no endpoints, then has one. Each record is entirely one path, and a record
    that opened remote waits out an empty Service instead of switching."""
    core_mode(monkeypatch)
    from tests.unit.services.paid_calls.support import grant_token

    world = make_world(max_pages=50)
    fabric = Fabric({"core": world.app})
    live = {"on": False}
    outcomes = []
    for n in range(10):
        live["on"] = n >= 4
        plan = caps()
        record = await open_remote_record(
            claims(plan, jti=f"j{n}"), grant_token(plan=plan, jti=f"j{n}"), refresh=False,
            refresh_token=None, stage_deadline_s=60.0, orphan={},
            factory=lambda: remote_for(fabric, addresses=lambda: ["core"] if live["on"] else []),
        )
        outcomes.append("remote" if record else "legacy")
        if record is None:
            continue
        for page in (1, 2):
            if page == 2:
                live["on"] = False                      # the Service empties mid-record ...
                restore = asyncio.get_running_loop().call_later(0.05, live.update, {"on": True})   # ... and refills
            assert (await record.paid.ocr_page(record.run, IMAGE, "image/png", PageRef(page))).page_number == page
        restore.cancel()
        await record.paid.close_run(record.run, RunOutcome.COMPLETED)
    assert outcomes == ["legacy"] * 4 + ["remote"] * 6
    assert path_stats() == {"legacy:no_endpoints": 4, "remote:ok": 6}


async def test_a_legacy_record_reaches_the_gateway_and_the_route_binds_nothing_remote(monkeypatch) -> None:
    from app.api.routes.parsing import _record_paid_calls

    install_tripwire()
    try:
        from app.services.llm_gateway.gateway import (
            get_llm_gateway,  # after the install: the name is the wrapper
        )

        with _record_paid_calls(None):
            assert current_remote_record() is None and get_llm_gateway() is not None
        with pytest.raises(PaidCallOutsideCore):
            get_llm_gateway()
    finally:
        uninstall_tripwire()


async def test_a_remote_record_is_bound_for_the_parsers_and_unbound_after(monkeypatch) -> None:
    from app.api.routes.parsing import _record_paid_calls

    core_mode(monkeypatch)
    _, record = await opened()
    with _record_paid_calls(record):
        assert current_remote_record() is record
    assert current_remote_record() is None


async def test_a_route_whose_parser_makes_its_own_calls_is_always_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    core_mode(monkeypatch)
    with paths.legacy_only():
        _, record = await opened()
    assert record is None and path_stats() == {"legacy:route": 1}
    _, record = await opened()                              # outside the block the same record is remote again
    assert record is not None


def test_table_plan_values_are_what_the_issuer_signs() -> None:
    assert {p.value for p in TablesPlan} == {"allowed", "plain"}
