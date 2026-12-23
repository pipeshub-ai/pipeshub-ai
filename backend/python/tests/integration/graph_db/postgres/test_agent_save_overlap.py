"""PostgreSQL: two saves of one agent at the same moment. The same cases as
``tests/integration/graph_db/test_agent_save_overlap_real_backends.py``. Needs a migrated database: PG_CORE_URL,
PG_POOLER=none.
"""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import agent_save_overlap_support as cases

from .test_access import w as w

if TYPE_CHECKING:
    from .test_access import World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture
def agent(w: World) -> cases.Agent:
    return cases.Agent(w.p, w.org, uuid.uuid4().hex[:10])


async def test_a_save_does_not_undo_a_limit_set_meanwhile(agent: cases.Agent) -> None:
    await cases.check_a_save_does_not_undo_a_limit_set_meanwhile(agent)


async def test_a_save_does_not_widen_an_agent_turned_into_a_service_agent_meanwhile(agent: cases.Agent) -> None:
    await cases.check_a_save_does_not_widen_an_agent_turned_into_a_service_agent_meanwhile(agent)


async def test_a_save_does_not_widen_an_agent_that_lost_its_account_meanwhile(agent: cases.Agent) -> None:
    await cases.check_a_save_does_not_widen_an_agent_that_lost_its_account_meanwhile(agent)


async def test_the_account_is_not_removed_when_a_source_was_added_meanwhile(agent: cases.Agent) -> None:
    await cases.check_the_account_is_not_removed_when_a_source_was_added_meanwhile(agent)


async def test_the_account_is_removed_from_an_unchanged_agent(agent: cases.Agent) -> None:
    await cases.check_the_account_is_removed_from_an_unchanged_agent(agent)


async def test_a_conversion_shares_the_agent_only_when_it_is_saved(agent: cases.Agent) -> None:
    await cases.check_a_conversion_shares_the_agent_only_when_it_is_saved(agent)


async def test_a_refused_save_changes_nothing(agent: cases.Agent) -> None:
    await cases.check_a_refused_save_changes_nothing(agent)


async def test_the_later_save_waits_and_reads_what_the_earlier_one_left(agent: cases.Agent) -> None:
    await cases.check_the_later_save_waits_and_reads_what_the_earlier_one_left(agent)
