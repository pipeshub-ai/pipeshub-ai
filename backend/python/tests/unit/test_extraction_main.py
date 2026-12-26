from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI

import app.extraction_main as extraction_main


@pytest.fixture(autouse=True)
def _no_fleet_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests stand in for the services' collaborators; the fleet Redis binding is exercised, unpatched, in
    tests/unit/services/messaging/test_fleet_state_startup.py and the spend integration tests."""
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setattr("app.extraction_main.bind_service_fleet", AsyncMock(return_value=MagicMock(aclose=AsyncMock())))



@pytest.mark.parametrize(("raw", "slots"), [(None, 8), ("eight", 8), ("", 8), ("0", 1), ("3", 3)])
async def test_entity_extraction_slots_fall_back_instead_of_failing_startup(monkeypatch, raw, slots):
    if raw is None:
        monkeypatch.delenv("MAX_CONCURRENT_ENTITY_EXTRACTIONS", raising=False)
    else:
        monkeypatch.setenv("MAX_CONCURRENT_ENTITY_EXTRACTIONS", raw)
    container = MagicMock()
    app = FastAPI()
    with (
        patch.object(extraction_main, "_get_initialized_container", AsyncMock(return_value=container)),
        patch.object(extraction_main, "DocumentExtraction"),
        patch.object(extraction_main, "mark_process_non_dumpable"),
    ):
        async with extraction_main.lifespan(app):
            assert await _free_slots(app.state.entity_extraction_semaphore) == slots


async def _free_slots(semaphore) -> int:
    """Count permits through the public API, then give them back."""
    taken = 0
    while not semaphore.locked():
        await semaphore.acquire()
        taken += 1
    for _ in range(taken):
        semaphore.release()
    return taken



def test_classify_body_is_capped_before_parsing() -> None:
    from app.api.middlewares.body_limit import BodyLimitMiddleware
    from app.api.routes.extraction import (
        CLASSIFY_PATH,
        ENTITIES_PATH,
        MAX_CLASSIFY_REQUEST_BYTES,
    )

    caps = [m.kwargs["limits"] for m in extraction_main.app.user_middleware if m.cls is BodyLimitMiddleware]
    assert caps == [dict.fromkeys((CLASSIFY_PATH, ENTITIES_PATH), MAX_CLASSIFY_REQUEST_BYTES)]
    # Every route that takes a body.
    assert {r.path for r in extraction_main.app.routes if "POST" in (getattr(r, "methods", None) or ())} == set(caps[0])
