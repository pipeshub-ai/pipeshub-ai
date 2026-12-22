"""Every writer of a duplicate copy's owed markers reads the named-entity flag the same way: a settings read that fails means the copy
owes its mentions (a marker that was not needed is settled SKIPPED; a copy written without one never gets its mentions)."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.pipeline.runtime import build_pipeline_runtime
from app.services.featureflag import platform_settings
from app.services.messaging.kafka.handlers.record import RecordEventHandler


def _unreadable_config() -> MagicMock:
    config = MagicMock()
    config.get_config = AsyncMock(side_effect=ConnectionError("the store went away"))
    return config


@pytest.mark.asyncio
async def test_the_helper_reads_a_failed_read_as_owed_and_a_saved_flag_as_saved() -> None:
    assert await platform_settings.named_entities_owed(_unreadable_config()) is True
    config = MagicMock()
    config.get_config = AsyncMock(return_value={"featureFlags": {"ENABLE_NAMED_ENTITY_EXTRACTION": False}})
    assert await platform_settings.named_entities_owed(config) is False


@pytest.mark.asyncio
async def test_the_classify_end_promotion_and_the_follower_read_a_failed_read_as_owed() -> None:
    sink = MagicMock()
    sink.blob_storage = AsyncMock()
    runtime = build_pipeline_runtime(
        logger=MagicMock(), config_service=_unreadable_config(), graph=AsyncMock(), sink=sink,
        document_extraction=AsyncMock(), extraction_client=None, record_from_document=MagicMock(),  # type: ignore[arg-type]
    )
    assert await runtime.queued_copies._entities_owed() is True
    assert await runtime.follower_enrichment._entities_owed() is True  # type: ignore[misc]


@pytest.mark.asyncio
async def test_the_record_handlers_promotion_reads_a_failed_read_as_owed() -> None:
    handler = RecordEventHandler.__new__(RecordEventHandler)
    handler.event_processor = MagicMock(config_service=_unreadable_config())
    assert await handler._entities_owed() is True


@pytest.mark.asyncio
async def test_a_failed_read_is_logged_once_by_its_error_class(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    import logging

    monkeypatch.setattr(platform_settings, "_owed_read_failures_logged", set())
    with caplog.at_level(logging.WARNING, logger=platform_settings.__name__):
        for _ in range(3):
            assert await platform_settings.named_entities_owed(_unreadable_config()) is True
    lines = [r.getMessage() for r in caplog.records if "named_entities_owed" in r.getMessage()]
    assert len(lines) == 1 and "ConfigStoreUnavailable" in lines[0] and "the store went away" not in lines[0], lines
