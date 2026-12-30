"""The recovery pass runs the owed-copy repair, and a failed repair does not end the pass."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.indexing_main as indexing_main
from app.modules.pipeline.owed_repair import RepairResult


def _container() -> MagicMock:
    container = MagicMock()
    container.config_service.return_value = MagicMock()
    return container


@pytest.mark.asyncio
async def test_a_failed_repair_is_logged_and_does_not_end_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.pipeline.owed_repair as owed_repair
    import app.services.featureflag.platform_settings as settings

    repair = AsyncMock(side_effect=ConnectionError("store down"))
    monkeypatch.setattr(owed_repair, "repair_unmarked_copies", repair)
    monkeypatch.setattr(settings, "is_named_entity_extraction_enabled", AsyncMock(return_value=True))
    await indexing_main._repair_unmarked_copies(_container(), MagicMock(), logging.getLogger("t"), ["org-1"])
    repair.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_unreadable_entity_setting_repairs_the_copies_as_owing_their_mentions(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.pipeline.owed_repair as owed_repair
    import app.services.featureflag.platform_settings as settings

    repair = AsyncMock(return_value=RepairResult())
    monkeypatch.setattr(owed_repair, "repair_unmarked_copies", repair)
    monkeypatch.setattr(settings, "is_named_entity_extraction_enabled", AsyncMock(side_effect=ConnectionError("config down")))
    await indexing_main._repair_unmarked_copies(_container(), MagicMock(), logging.getLogger("t"), ["org-1"])
    repair.assert_awaited_once()
    assert repair.await_args.kwargs["entities_owed"] is True


def test_the_recovery_pass_calls_the_repair() -> None:
    import inspect

    assert "_repair_unmarked_copies(app_container, graph_provider, logger, org_ids)" in inspect.getsource(indexing_main.recover_in_progress_records)


@pytest.mark.asyncio
async def test_a_store_with_no_schema_gate_is_not_repaired_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.pipeline.owed_repair as owed_repair

    repair = AsyncMock()
    monkeypatch.setattr(owed_repair, "repair_unmarked_copies", repair)
    graph = MagicMock()
    graph.has_owed_copy_schema_gate.return_value = False
    await indexing_main._repair_unmarked_copies(_container(), graph, logging.getLogger("t"), ["org-1"])
    repair.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_organisation_gets_the_whole_share_of_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.pipeline.owed_repair as owed_repair
    import app.services.featureflag.platform_settings as settings

    seconds: list[float] = []

    async def repair(graph: object, org_id: str, places: object, **kwargs: float) -> RepairResult:
        seconds.append(kwargs["seconds"])
        return RepairResult()

    monkeypatch.setattr(owed_repair, "repair_unmarked_copies", repair)
    monkeypatch.setattr(settings, "is_named_entity_extraction_enabled", AsyncMock(return_value=False))
    await indexing_main._repair_unmarked_copies(_container(), MagicMock(), logging.getLogger("t"), ["org-1"])
    total = max(1.0, indexing_main.messaging_env.stale_recovery_interval_seconds) * owed_repair.REPAIR_SHARE
    assert seconds == [pytest.approx(total)]
