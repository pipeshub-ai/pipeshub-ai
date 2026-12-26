"""A direct grant on a knowledge base counts only with a knowledge-base role, on the PostgreSQL provider: the checks every
store answers the same (tests/integration/graph_db/test_kb_direct_grant_role_real_backends.py)."""
from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from tests.integration.graph_db.test_kb_direct_grant_role_real_backends import (
    build,
    check,
)
from tests.integration.graph_db.test_kb_role_through_team_real_backends import (
    _Member,
    check_hidden_kb_opened_through_a_team,
)
from tests.integration.kb_org import bound_to_org

from .pg_support import OrgBound, new_org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(pg_provider) -> AsyncIterator[tuple]:
    org = new_org()
    async with contextlib.AsyncExitStack() as cleanup:
        yield await build(OrgBound(pg_provider, org), org, cleanup)


async def test_a_direct_grant_on_a_knowledge_base_counts_only_with_a_role(world: tuple) -> None:
    await check(world)


async def test_opening_a_hidden_kb_through_a_team_leaves_no_own_grant(world: tuple) -> None:
    graph, org_id, users, kb = world[:4]
    service = bound_to_org(KnowledgeBaseService(logging.getLogger("kb-team-pg"), graph, MagicMock()), org_id)
    await check_hidden_kb_opened_through_a_team(
        graph, service, org_id, users["reader"][1], _Member(*users["member"]), f"team-{kb.removeprefix('kb-')}")
