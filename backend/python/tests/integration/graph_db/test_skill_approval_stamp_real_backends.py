"""Approving a learned skill stores the approval stamp, on a real Neo4j and a real ArangoDB.

`GraphSkillStore.create_skill(approved_by=...)` writes `approvedBy` and `approvedAtTimestamp` on the skill document. Both
engines validate the document against the `agentSkills` rule (strict on ArangoDB), so a rule that lacks the two fields
refuses the approval; the stamp must also survive the skill's later update and let it be deleted.

Runs on Neo4j and ArangoDB (backend-matrix). Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    org_document,
)
from tests.support.skill_stores import skill_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

SKILLS = CollectionNames.AGENT_SKILLS.value
logger = logging.getLogger("skill-approval-stamp-it")


def _md(body: str) -> str:
    return f"---\nname: approved-one\ndescription: Use when approving\n---\n\n{body}\n"


@pytest.fixture(params=["neo4j", "arango"])
async def provider(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[object]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            p = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "skill_approval_stamp_it"))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        cleanup.push_async_callback(p.disconnect)
        yield p


@pytest.fixture
async def org(provider) -> AsyncIterator[str]:
    org = f"it-appr-{uuid.uuid4().hex[:10]}"
    async with org_document(provider, org):
        yield org


async def test_an_approved_skill_is_stored_with_its_stamp_then_updated_and_deleted(provider, org: str) -> None:
    store = skill_store(provider, org, "learner-1", visibility_scope="learner-1")

    await store.create_skill("approved-one", _md("v1"), approved_by="reviewer-1")

    doc = await provider.get_document(f"{org}_approved-one", SKILLS)
    assert doc["approvedBy"] == "reviewer-1"
    assert isinstance(doc["approvedAtTimestamp"], (int, float))
    await store.update_skill("approved-one", _md("v2"))
    again = await provider.get_document(f"{org}_approved-one", SKILLS)
    assert again["approvedBy"] == "reviewer-1" and again["content"].rstrip().endswith("v2")
    assert await store.delete_skill("approved-one") is True
    assert await provider.get_document(f"{org}_approved-one", SKILLS) is None
