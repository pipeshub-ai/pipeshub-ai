"""``skillOrphans``: versions no live skill owns and stale suggestions."""

from __future__ import annotations

from app.config.constants.arangodb import CollectionNames as C
from app.services.janitor.tasks.skill_orphans import SkillOrphansTask
from tests.unit.services.janitor.support import DAY, NOW, FakeGraph, make_ctx

SKILLS = C.AGENT_SKILLS.value
VERSIONS = C.AGENT_SKILL_VERSIONS.value
CANDIDATES = C.AGENT_SKILL_CANDIDATES.value


def _graph() -> FakeGraph:
    graph = FakeGraph()
    graph.put(SKILLS, "s-live", orgId="org-a", name="live", createdAtTimestamp=NOW - 20 * DAY)
    graph.put(VERSIONS, "live_v1", orgId="org-a", name="live", createdAtTimestamp=NOW - 10 * DAY)
    graph.put(VERSIONS, "earlier_v1", orgId="org-a", name="live", createdAtTimestamp=NOW - 25 * DAY)
    graph.put(VERSIONS, "gone_v1", orgId="org-a", name="gone", createdAtTimestamp=NOW - 10 * DAY)
    graph.put(VERSIONS, "gone_fresh", orgId="org-a", name="gone", createdAtTimestamp=NOW - DAY)
    return graph


async def test_versions_without_a_live_owner_go_once_old_enough() -> None:
    graph = _graph()

    result = await SkillOrphansTask().run_batch(make_ctx(graph))

    assert result.deleted == 2
    assert not graph.has(VERSIONS, "earlier_v1") and not graph.has(VERSIONS, "gone_v1")
    assert graph.has(VERSIONS, "live_v1") and graph.has(VERSIONS, "gone_fresh")
    assert result.cursor == {"org": "org-a", "phase": CANDIDATES, "after": None}


async def test_dry_run_deletes_nothing() -> None:
    graph = _graph()

    result = await SkillOrphansTask().run_batch(make_ctx(graph, dry_run=True))

    assert result.deleted == 2 and graph.has(VERSIONS, "gone_v1")


async def test_candidates_expire_after_their_window() -> None:
    graph = FakeGraph()
    graph.put(CANDIDATES, "c-old", orgId="org-a", createdAtTimestamp=NOW - 100 * DAY)
    graph.put(CANDIDATES, "c-new", orgId="org-a", createdAtTimestamp=NOW - 10 * DAY)
    cursor = {"org": "org-a", "phase": CANDIDATES}

    result = await SkillOrphansTask().run_batch(make_ctx(graph, cursor=cursor))

    assert result.deleted == 1 and not graph.has(CANDIDATES, "c-old") and graph.has(CANDIDATES, "c-new")
    assert result.cursor == {} and not result.more


async def test_the_candidate_window_is_a_setting() -> None:
    graph = FakeGraph()
    graph.put(CANDIDATES, "c", orgId="org-a", createdAtTimestamp=NOW - 10 * DAY)
    cursor = {"org": "org-a", "phase": CANDIDATES}

    result = await SkillOrphansTask().run_batch(make_ctx(graph, cursor=cursor, raw={"skillCandidateMaxAgeDays": 7}))

    assert result.deleted == 1
