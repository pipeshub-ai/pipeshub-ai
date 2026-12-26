"""Skill history is read only by who edits the skill; the skills page reads each imported bundle once per content."""

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agents.agent_loop.skills.graph_store import (
    SkillRole,
    SkillScope,
    SkillShare,
    SkillSharing,
)

MODULE = "app.api.routes.skills"


def _skill(version: str) -> MagicMock:
    skill = MagicMock()
    skill.metadata.version = version
    skill.metadata.updated_at = "2024-01-01"
    return skill


def _shared_ctx(*, user_key: str = "viewer", editors: tuple[str, ...] = ()) -> dict[str, Any]:
    """A caller's context for a skill written by "author", shared with the org to view and with ``editors`` to edit."""
    shares = (
        SkillShare("org", None, SkillRole.VIEWER),
        *(SkillShare("user", editor, SkillRole.EDITOR) for editor in editors),
    )
    store = MagicMock()
    store.sharing = AsyncMock(return_value=SkillSharing(SkillScope.ORG, None, "author", False, shares))
    store.get_provenance = AsyncMock(return_value=None)
    store.label = AsyncMock(return_value=None)
    store.file_warnings = AsyncMock(return_value={})
    return {"store": store, "userKey": user_key, "userId": f"{user_key}-id", "teams": {}, "graph_provider": AsyncMock()}


def _manager() -> AsyncMock:
    manager = AsyncMock()
    manager.get_skill = AsyncMock(return_value=_skill("1.0.2"))
    manager.get_version = AsyncMock(return_value=_skill("1.0.0"))
    manager.list_versions = AsyncMock(return_value=[MagicMock(version="1.0.0", updated_by=None, created_at="1", summary="")])
    return manager


class TestHistoryIsForWhoEditsTheSkill:
    @pytest.fixture(autouse=True)
    def _plain_skills(self) -> Any:  # noqa: ANN401
        with (
            patch(f"{MODULE}._skill_to_dict", lambda skill: {"version": skill.metadata.version}),
            patch(f"{MODULE}.current_org_id", return_value="org-1"),
        ):
            yield

    async def test_a_viewer_gets_no_old_version_and_the_answer_of_a_missing_one(self) -> None:
        from app.api.routes.skills import get_version

        manager = _manager()
        with patch(f"{MODULE}._build_manager", AsyncMock(return_value=(manager, _shared_ctx()))):
            with pytest.raises(HTTPException) as old:
                await get_version(MagicMock(), "shared", "1.0.0")
            with pytest.raises(HTTPException) as missing:
                await get_version(MagicMock(), "shared", "9.9.9")
            current = await get_version(MagicMock(), "shared", "1.0.2")
        assert (old.value.status_code, old.value.detail) == (missing.value.status_code, missing.value.detail)
        assert old.value.status_code == 404
        assert current.status_code == 200
        manager.get_version.assert_not_awaited()

    async def test_a_viewer_lists_only_the_current_version(self) -> None:
        from app.api.routes.skills import list_versions

        manager = _manager()
        with patch(f"{MODULE}._build_manager", AsyncMock(return_value=(manager, _shared_ctx()))):
            resp = await list_versions(MagicMock(), "shared")
        assert [(v["version"], v["current"]) for v in json.loads(resp.body)["versions"]] == [("1.0.2", True)]
        manager.list_versions.assert_not_awaited()

    @pytest.mark.parametrize(
        "ctx",
        [
            _shared_ctx(user_key="author"),
            _shared_ctx(user_key="ed", editors=("ed",)),
        ],
        ids=["owner", "editor"],
    )
    async def test_who_edits_it_reads_the_history(self, ctx: dict[str, Any]) -> None:
        from app.api.routes.skills import get_version, list_versions

        manager = _manager()
        with patch(f"{MODULE}._build_manager", AsyncMock(return_value=(manager, ctx))):
            old = await get_version(MagicMock(), "shared", "1.0.0")
            listed = await list_versions(MagicMock(), "shared")
        assert json.loads(old.body)["version"] == "1.0.0"
        assert [v["version"] for v in json.loads(listed.body)["versions"]] == ["1.0.2", "1.0.0"]


class TestListingReadsEachBundleOnce:
    @pytest.fixture(autouse=True)
    def _empty_cache(self) -> Any:  # noqa: ANN401
        with patch(f"{MODULE}._LISTED_BUNDLES", OrderedDict()):
            yield

    async def test_a_bundle_read_before_is_not_downloaded_again_and_an_edit_is_read(self, skill_blobs) -> None:
        from app.agents.agent_loop.skills.graph_store import GraphSkillStore
        from app.api.routes.skills import _current_bundle, _listed_bundle
        from tests.unit.agents.adapter.test_skills_graph_store import (
            _SKILL_MD,
            FakeGraphProvider,
        )

        graph = FakeGraphProvider()
        store = GraphSkillStore(graph, "org-1", "user-1")
        await store.create_skill("deploy-service", _SKILL_MD, resources={"a.md": "a"})
        first = await _listed_bundle(graph, "org-1", "deploy-service")
        assert first == await _current_bundle(graph, "org-1", "deploy-service")

        documents = dict(skill_blobs.documents)
        skill_blobs.documents.clear()  # any download now fails
        assert await _listed_bundle(graph, "org-1", "deploy-service") == first

        skill_blobs.documents.update(documents)
        await store.write_resource("deploy-service", "a.md", "changed")
        digest, files = await _listed_bundle(graph, "org-1", "deploy-service")
        assert digest != first[0] and files["a.md"] == b"changed"

    async def test_reviews_run_concurrently_within_a_bound_and_are_still_decided_each_time(self) -> None:
        from app.api.routes import skills as routes

        running = peak = 0
        full, release = asyncio.Event(), asyncio.Event()

        async def bundle(_graph: object, _org: str, name: str) -> tuple[str, dict[str, bytes]]:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            if running == routes._REVIEW_READS:
                full.set()
            await release.wait()
            running -= 1
            return f"sha256:{name}", {"SKILL.md": b"x"}

        trust = MagicMock()
        trust.standing = AsyncMock(side_effect=lambda _o, name, digest, _f: {"state": "trusted", "digest": digest})
        names = [f"s{i}" for i in range(20)]
        with (
            patch(f"{MODULE}._listed_bundle", bundle),
            patch(f"{MODULE}.SkillTrust", return_value=trust),
            patch(f"{MODULE}.current_org_id", return_value="org-1"),
        ):
            reviews = asyncio.ensure_future(routes._review_standings(MagicMock(), {"graph_provider": None}, names))
            # Reviews run one at a time would never fill the bound: the wait ends instead of hanging.
            await asyncio.wait_for(full.wait(), 10)
            for _ in range(len(names)):
                await asyncio.sleep(0)  # every other review gets a turn to try to start past the bound
            release.set()
            out = await asyncio.wait_for(reviews, 10)
        assert out == {n: {"state": "trusted", "digest": f"sha256:{n}"} for n in names}
        assert peak == routes._REVIEW_READS
        assert trust.standing.await_count == len(names)
