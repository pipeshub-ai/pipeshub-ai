"""PostgreSQL: saves by tokens with a knowledge limit at the same moment. The same case as
``tests/integration/graph_db/test_limited_agent_save_overlap_real_backends.py``. Needs a migrated database: PG_CORE_URL,
PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import limited_agent_save_overlap_support as cases

from .test_access import w as w
from .test_agent_save_overlap import agent as agent

if TYPE_CHECKING:
    from tests.integration.graph_db.agent_save_overlap_support import Agent

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def test_limited_saves_at_the_same_moment_keep_each_others_changes(agent: Agent) -> None:
    await cases.check_limited_saves_at_the_same_moment_keep_each_others_changes(agent)
