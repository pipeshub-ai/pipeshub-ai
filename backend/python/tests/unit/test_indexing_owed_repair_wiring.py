"""The recovery pass runs the owed-copy repair for each organisation, and one organisation's failure does not stop the later ones."""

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
async def test_each_organisation_is_repaired_and_one_failure_does_not_stop_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.pipeline.owed_repair as owed_repair
    import app.services.featureflag.platform_settings as settings

    seen: list[str] = []

    async def repair(graph: object, org_id: str, places: object, **kwargs: object) -> RepairResult:
        seen.append(org_id)
        if org_id == "org-b":
            raise ConnectionError("store down")
        return RepairResult(scanned=3, marked=1, done=True)

    monkeypatch.setattr(owed_repair, "repair_unmarked_copies", repair)
    monkeypatch.setattr(settings, "is_named_entity_extraction_enabled", AsyncMock(return_value=True))
    await indexing_main._repair_unmarked_copies(_container(), MagicMock(), logging.getLogger("t"), ["org-a", "org-b", "org-c"])
    assert seen == ["org-a", "org-b", "org-c"]


@pytest.mark.asyncio
async def test_the_repair_is_off_for_a_pass_when_the_entity_setting_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.pipeline.owed_repair as owed_repair
    import app.services.featureflag.platform_settings as settings

    repair = AsyncMock()
    monkeypatch.setattr(owed_repair, "repair_unmarked_copies", repair)
    monkeypatch.setattr(settings, "is_named_entity_extraction_enabled", AsyncMock(side_effect=ConnectionError("config down")))
    await indexing_main._repair_unmarked_copies(_container(), MagicMock(), logging.getLogger("t"), ["org-a"])
    repair.assert_not_awaited()


def test_the_recovery_pass_calls_the_repair() -> None:
    import inspect

    assert "_repair_unmarked_copies(app_container, graph_provider, logger, org_ids)" in inspect.getsource(indexing_main.recover_in_progress_records)
