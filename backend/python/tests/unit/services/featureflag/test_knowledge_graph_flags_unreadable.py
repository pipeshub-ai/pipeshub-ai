"""An unreadable settings read keeps an org's people-and-companies opt-out:
the knowledge-graph flags answer it off, and every other flag its default."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from app.services.featureflag import platform_settings
from app.services.featureflag.platform_settings import knowledge_graph_flags


def _config(get_config: AsyncMock) -> MagicMock:
    config = MagicMock()
    config.get_config = get_config
    return config


async def test_a_failed_read_keeps_people_and_companies_off() -> None:
    flags = await knowledge_graph_flags(_config(AsyncMock(side_effect=ConnectionError("store down"))))
    assert flags.people_and_companies is False
    assert flags.tools is True and flags.record_query is False


async def test_the_read_asks_the_store_to_say_when_it_could_not_answer() -> None:
    # A store that cannot answer hands get_config's default back unless asked to raise, which would read as "absent".
    get_config = AsyncMock(return_value={})
    await knowledge_graph_flags(_config(get_config))
    assert get_config.await_args.kwargs.get("raise_on_error") is True


async def test_a_readable_setting_is_answered_as_saved() -> None:
    saved = {"featureFlags": {"KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES": True, "KNOWLEDGE_GRAPH_TOOLS": False}}
    flags = await knowledge_graph_flags(_config(AsyncMock(return_value=saved)))
    assert flags.people_and_companies is True and flags.tools is False


async def test_settings_without_the_flag_answer_its_release_default() -> None:
    flags = await knowledge_graph_flags(_config(AsyncMock(return_value={"featureFlags": {}})))
    assert flags.people_and_companies is platform_settings.platform_flag_default("KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES")
