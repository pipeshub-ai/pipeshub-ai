"""Saves by tokens with a knowledge limit at the same moment, on a real Neo4j and ArangoDB; see ``limited_agent_save_overlap_support``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import limited_agent_save_overlap_support as cases

from .test_agent_save_overlap_real_backends import agent as agent

if TYPE_CHECKING:
    from tests.integration.graph_db.agent_save_overlap_support import Agent

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def test_limited_saves_at_the_same_moment_keep_each_others_changes(agent: Agent) -> None:
    await cases.check_limited_saves_at_the_same_moment_keep_each_others_changes(agent)
