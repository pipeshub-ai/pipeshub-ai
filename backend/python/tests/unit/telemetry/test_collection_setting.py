"""The setting watcher a build without the push plug-in runs: the gauge and consent follow the stored setting."""

import asyncio
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.plugins.telemetry import collection_setting, flag
from app.plugins.telemetry.collection_setting import (
    CollectionSettingWatcher,
    apply_stored_setting,
)

MODULE = "app.plugins.telemetry.collection_setting"


def _config(value: object) -> MagicMock:
    service = MagicMock()
    service.get_config = AsyncMock(return_value=value)
    return service


@pytest.fixture(autouse=True)
def _restore_consent() -> Iterator[None]:
    yield
    flag.set_collection_consent(flag.METRICS_CONSENT_DEFAULT)


async def test_without_consent_gating_the_gauge_follows_the_setting_and_the_push_interval_paces_it(monkeypatch) -> None:
    monkeypatch.setattr(f"{MODULE}.COLLECTION_NEEDS_CONSENT", False)
    with patch(f"{MODULE}.set_metric_collection_enabled") as gauge:
        wait = await apply_stored_setting(_config({"enableMetricCollection": "false", "pushIntervalMs": "60000"}), "query_service")
    gauge.assert_called_once_with("query_service", False)
    assert wait == 60


async def test_an_unset_setting_takes_the_edition_default_and_a_bad_interval_the_default_one(monkeypatch) -> None:
    monkeypatch.setattr(f"{MODULE}.COLLECTION_NEEDS_CONSENT", False)
    monkeypatch.setattr(f"{MODULE}.METRICS_CONSENT_DEFAULT", True)
    with patch(f"{MODULE}.set_metric_collection_enabled") as gauge:
        wait = await apply_stored_setting(_config('{"pushIntervalMs": "-5"}'), "indexing_service")
    gauge.assert_called_once_with("indexing_service", True)
    assert wait == collection_setting.DEFAULT_INTERVAL_MS / 1000


async def test_where_recording_waits_for_consent_an_opt_out_drops_what_was_gathered(monkeypatch) -> None:
    monkeypatch.setattr(f"{MODULE}.COLLECTION_NEEDS_CONSENT", True)
    with patch(f"{MODULE}.set_metric_collection_enabled") as gauge, patch(f"{MODULE}.METRICS_BACKEND") as backend, patch(
        f"{MODULE}.event_buffer"
    ) as buffer:
        wait = await apply_stored_setting(_config({"enableMetricCollection": "false"}), "query_service")
    gauge.assert_not_called()
    backend.reset.assert_called_once()
    buffer.switch_off.assert_called_once()
    assert wait == collection_setting.CONSENT_POLL_INTERVAL_S


async def test_where_recording_waits_for_consent_an_opt_in_gives_it(monkeypatch) -> None:
    monkeypatch.setattr(f"{MODULE}.COLLECTION_NEEDS_CONSENT", True)
    flag.set_collection_consent(False)
    with patch(f"{MODULE}.set_metric_collection_enabled") as gauge:
        wait = await apply_stored_setting(_config({"enableMetricCollection": "true", "pushIntervalMs": "60000"}), "q")
    assert flag._Consent.given is True
    gauge.assert_called_once_with("q", True)
    assert wait == collection_setting.CONSENT_POLL_INTERVAL_S


async def test_a_failed_read_is_logged_without_its_text_and_the_loop_goes_on(caplog) -> None:
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=RuntimeError("secret-ish store text"))
    watcher = CollectionSettingWatcher(service, "query_service", MagicMock())
    sleeps = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    with patch(f"{MODULE}.asyncio.sleep", sleep), pytest.raises(asyncio.CancelledError):
        await watcher._run()
    assert service.get_config.await_count == 2
    assert sleeps == [collection_setting.CONSENT_POLL_INTERVAL_S] * 2
    assert "secret-ish store text" not in caplog.text


async def test_switched_off_it_does_not_start(monkeypatch) -> None:
    monkeypatch.setenv("TELEMETRY_COLLECTION_FLAG", "false")
    monkeypatch.setattr(f"{MODULE}.telemetry_enabled", lambda: False)
    watcher = CollectionSettingWatcher(_config({}), "query_service", MagicMock())
    await watcher.start()
    assert watcher._task is None


async def test_a_store_outage_raises_instead_of_reading_as_the_edition_default() -> None:
    service = _config({})
    await apply_stored_setting(service, "query_service")
    assert service.get_config.await_args.kwargs["raise_on_error"] is True
