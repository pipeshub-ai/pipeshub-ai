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
    graph.put(SKILLS, "s-live", orgId="org-a", name="live", generation="g-live", createdAtTimestamp=NOW - 20 * DAY)
    graph.put(VERSIONS, "live_v1", orgId="org-a", name="live", generation="g-live", createdAtTimestamp=NOW - 10 * DAY)
    graph.put(VERSIONS, "earlier_v1", orgId="org-a", name="live", generation="g-old", createdAtTimestamp=NOW - 25 * DAY)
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


async def test_history_stamped_by_a_first_edit_during_the_pass_stays() -> None:
    """A skill from before generations is edited between the page read and the skill read: its history gets the
    generation, then the skill does. The version as paged has none, but it is read again before it is judged."""

    class EditedMidPass(FakeGraph):
        async def get_nodes_by_filters(self, collection: str, filters: dict, *args: object, **kwargs: object) -> list[dict]:
            if collection == SKILLS:
                self.docs[VERSIONS]["legacy_v1"]["generation"] = "g-first"
                self.docs[SKILLS]["s"]["generation"] = "g-first"
            return await super().get_nodes_by_filters(collection, filters, *args, **kwargs)

    graph = EditedMidPass()
    graph.put(SKILLS, "s", orgId="org-a", name="n", createdAtTimestamp=NOW - 20 * DAY)
    graph.put(VERSIONS, "legacy_v1", orgId="org-a", name="n", createdAtTimestamp=NOW - 10 * DAY)

    result = await SkillOrphansTask().run_batch(make_ctx(graph))

    assert result.deleted == 0 and graph.has(VERSIONS, "legacy_v1")


async def test_ownership_is_told_by_generation_not_by_age() -> None:
    """A version the live skill archived stays though it is dated before the skill (clocks of two servers); one an
    earlier creation left goes though it is dated after the live skill was created (a delete whose purge failed)."""
    graph = FakeGraph()
    graph.put(SKILLS, "s", orgId="org-a", name="n", generation="g-now", createdAtTimestamp=NOW - 20 * DAY)
    graph.put(VERSIONS, "mine_skewed", orgId="org-a", name="n", generation="g-now", createdAtTimestamp=NOW - 21 * DAY)
    graph.put(VERSIONS, "left_late", orgId="org-a", name="n", generation="g-before", createdAtTimestamp=NOW - 10 * DAY)

    result = await SkillOrphansTask().run_batch(make_ctx(graph))

    assert result.deleted == 1
    assert graph.has(VERSIONS, "mine_skewed") and not graph.has(VERSIONS, "left_late")


async def test_an_orphan_takes_the_files_only_it_names(skill_blobs) -> None:
    graph = _graph()
    gone, shared, live, fresh = [await skill_blobs.put("org-a", "k", n, n.encode(), "text/plain") for n in ("gone", "shared", "live", "fresh")]
    graph.docs[VERSIONS]["gone_v1"]["resourceDocIds"] = [gone, shared]
    graph.docs[VERSIONS]["gone_fresh"]["resourceDocIds"] = [shared, fresh]
    graph.docs[VERSIONS]["earlier_v1"]["resourceDocIds"] = [live]
    graph.docs[SKILLS]["s-live"]["resourceDocIds"] = [live]

    result = await SkillOrphansTask().run_batch(make_ctx(graph))

    assert result.deleted == 2 and not graph.has(VERSIONS, "gone_v1")
    # Only gone_v1's own file goes: one a kept version or the live skill names stays.
    assert sorted(skill_blobs.documents.values()) == [b"fresh", b"live", b"shared"]


async def test_a_skill_whose_files_are_still_moving_out_of_the_graph_waits_for_a_later_pass(skill_blobs) -> None:
    """The move may hand a kept version a file an orphan names: purging on what the janitor read could take it."""
    graph = _graph()
    graph.docs[VERSIONS]["gone_v1"]["resourceDocIds"] = [await skill_blobs.put("org-a", "k", "a", b"a", "text/plain")]
    graph.docs[VERSIONS]["gone_fresh"].update(resourcePaths=["a.md"], resourceContents=["a"])

    result = await SkillOrphansTask().run_batch(make_ctx(graph))

    assert graph.has(VERSIONS, "gone_v1") and skill_blobs.documents, "the moving skill is left whole"
    assert result.deleted == 1 and not graph.has(VERSIONS, "earlier_v1"), "another skill's orphan still goes"


async def test_a_failed_purge_keeps_the_versions_for_the_next_pass(skill_blobs) -> None:
    from unittest.mock import AsyncMock, patch

    graph = _graph()
    graph.docs[VERSIONS]["gone_v1"]["resourceDocIds"] = [await skill_blobs.put("org-a", "k", "a", b"a", "text/plain")]

    with patch.object(skill_blobs, "purge", AsyncMock(side_effect=RuntimeError("storage down"))):
        result = await SkillOrphansTask().run_batch(make_ctx(graph))

    assert result.deleted == 0 and graph.has(VERSIONS, "gone_v1") and graph.has(VERSIONS, "earlier_v1")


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


async def test_unstamped_history_of_a_live_skill_stays_whoever_wrote_it() -> None:
    """A skill from before generations changed owner before any edit stamped its history: the old owner's revisions
    no longer match its author, but nothing says they are another creation's, not even a date before the skill's
    (clock skew). One with another generation goes."""
    graph = FakeGraph()
    graph.put(SKILLS, "s", orgId="org-a", name="n", createdBy="heir", createdAtTimestamp=NOW - 20 * DAY)
    graph.put(VERSIONS, "by_old_owner", orgId="org-a", name="n", updatedBy="leaver", createdAtTimestamp=NOW - 10 * DAY)
    graph.put(VERSIONS, "dated_before", orgId="org-a", name="n", updatedBy="leaver", createdAtTimestamp=NOW - 25 * DAY)
    graph.put(VERSIONS, "another_creation", orgId="org-a", name="n", generation="g-x", createdAtTimestamp=NOW - 25 * DAY)

    result = await SkillOrphansTask().run_batch(make_ctx(graph))

    assert result.deleted == 1
    assert graph.has(VERSIONS, "by_old_owner") and graph.has(VERSIONS, "dated_before")
    assert not graph.has(VERSIONS, "another_creation")
