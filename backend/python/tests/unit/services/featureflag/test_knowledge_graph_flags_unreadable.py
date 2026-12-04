"""A settings read that fails never widens exposure (the rule in ``knowledge_graph_flags``): the org's last
successfully read values answer it, and an org never read answers tools, people and companies and record query all
off. No ``config_service`` is the same case."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.featureflag import platform_settings
from app.services.featureflag.platform_settings import (
    bind_pinned_stages,
    knowledge_graph_flags,
)

_OFF_SAVED = {"featureFlags": {"KNOWLEDGE_GRAPH_TOOLS": False, "KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES": False}}
_ON_SAVED = {"featureFlags": {
    "KNOWLEDGE_GRAPH_TOOLS": True, "KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES": True, "KNOWLEDGE_GRAPH_RECORD_QUERY": True,
}}


@pytest.fixture(autouse=True)
def _clean() -> None:
    platform_settings.reset_last_read_knowledge_graph_flags()
    bind_pinned_stages(None)


def _config(get_config: AsyncMock) -> MagicMock:
    config = MagicMock()
    config.get_config = get_config
    return config


def _down() -> MagicMock:
    return _config(AsyncMock(side_effect=ConnectionError("store down")))


async def test_a_failed_read_of_an_org_never_read_closes_every_exposure_flag() -> None:
    flags = await knowledge_graph_flags(_down(), org_id="org-1")
    assert (flags.tools, flags.people_and_companies, flags.record_query) == (False, False, False)


async def test_a_failed_read_keeps_the_orgs_last_read_off_not_the_release_default() -> None:
    """The finding: an org's tools OFF used to become on (the release default) during an outage."""
    await knowledge_graph_flags(_config(AsyncMock(return_value=_OFF_SAVED)), org_id="org-1")
    flags = await knowledge_graph_flags(_down(), org_id="org-1")
    assert flags.tools is False and flags.people_and_companies is False


async def test_a_failed_read_keeps_the_orgs_last_read_on() -> None:
    """The other direction: an org that has the tools on keeps them through a blip, rather than losing them."""
    await knowledge_graph_flags(_config(AsyncMock(return_value=_ON_SAVED)), org_id="org-1")
    flags = await knowledge_graph_flags(_down(), org_id="org-1")
    assert (flags.tools, flags.people_and_companies, flags.record_query) == (True, True, True)


async def test_one_orgs_last_read_never_answers_for_another() -> None:
    await knowledge_graph_flags(_config(AsyncMock(return_value=_ON_SAVED)), org_id="org-1")
    other = await knowledge_graph_flags(_down(), org_id="org-2")
    unknown = await knowledge_graph_flags(_down(), org_id=None)
    assert (other.tools, other.record_query) == (False, False)
    assert (unknown.tools, unknown.record_query) == (False, False)


async def test_no_config_service_answers_the_last_read_or_closed_never_the_release_defaults() -> None:
    closed = await knowledge_graph_flags(None, org_id="org-1")
    assert (closed.tools, closed.people_and_companies, closed.record_query) == (False, False, False)
    await knowledge_graph_flags(_config(AsyncMock(return_value=_ON_SAVED)), org_id="org-1")
    assert (await knowledge_graph_flags(None, org_id="org-1")).record_query is True


async def test_a_failed_read_logs_the_rule_it_applied(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=platform_settings.logger.name):
        await knowledge_graph_flags(_down(), org_id="org-1")
    unreadable = [r for r in caplog.records if r.getMessage() == "knowledge_graph_flags.unreadable"]
    assert len(unreadable) == 1
    assert "store down" not in " ".join(r.getMessage() for r in caplog.records)


async def test_a_pinned_stage_is_never_read_so_a_failed_read_does_not_touch_it() -> None:
    bind_pinned_stages({"KNOWLEDGE_GRAPH_TOOLS": True, "KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES": True,
                        "KNOWLEDGE_GRAPH_RECORD_QUERY": True, "ENABLE_NAMED_ENTITY_EXTRACTION": False})
    get_config = AsyncMock(side_effect=AssertionError("a pinned stage was read"))
    flags = await knowledge_graph_flags(_config(get_config))
    assert (flags.tools, flags.people_and_companies, flags.record_query) == (True, True, True)
    get_config.assert_not_called()


async def test_the_read_asks_the_store_to_say_when_it_could_not_answer() -> None:
    # A store that cannot answer hands get_config's default back unless asked to raise, which would read as "absent".
    get_config = AsyncMock(return_value={})
    await knowledge_graph_flags(_config(get_config), org_id="org-1")
    assert get_config.await_args.kwargs.get("raise_on_error") is True


async def test_a_readable_setting_is_answered_as_saved() -> None:
    saved = {"featureFlags": {"KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES": True, "KNOWLEDGE_GRAPH_TOOLS": False}}
    flags = await knowledge_graph_flags(_config(AsyncMock(return_value=saved)), org_id="org-1")
    assert flags.people_and_companies is True and flags.tools is False


async def test_settings_without_the_flag_answer_its_release_default() -> None:
    flags = await knowledge_graph_flags(_config(AsyncMock(return_value={"featureFlags": {}})), org_id="org-1")
    assert flags.people_and_companies is platform_settings.platform_flag_default("KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES")
