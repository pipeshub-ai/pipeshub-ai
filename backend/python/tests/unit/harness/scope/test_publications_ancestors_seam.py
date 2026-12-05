"""The publications path (a record only a publication discloses, checked against the turn's scopes by where it sits)
under the ancestors extension point: identical with and without it, and the lookup is never called for scopes that
do not ask. A scope that asks gets one batched lookup."""

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.harness.knowledge.scope_overlay import within_scopes_by_place
from app.services.graph_db.interface import graph_db_provider as gdp
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from tests.support import scope_world as sw

if TYPE_CHECKING:
    from collections.abc import Iterator

SHAPES = ["neo4j", "arango"]


def _published_world(shape: str) -> Any:  # noqa: ANN401
    world = sw.ScopeWorld.build()
    world.revoke(sw.REC_B)  # the reader reaches grp-b but not rec-b on their own: rec-b reaches them only published
    return world.install(MagicMock(spec=IGraphDBProvider), shape=shape)


FILTERS = [
    {"apps": [], "kb": [], "recordGroups": [sw.GRP_B], "strictScope": True},
    {"apps": [], "kb": [], "recordGroups": [sw.GRP_1], "strictScope": True},
    {"apps": [], "kb": [], "records": [sw.FOLDER], "strictScope": True},
    {"apps": [sw.APP_B], "kb": [], "allowedApps": [sw.APP_B]},
    {"apps": [sw.APP_A], "kb": [], "allowedApps": [sw.APP_A]},
    {},
]
IDS = [sw.REC_B, sw.REC_G2, sw.REC_IN, sw.REC_OUT]


@pytest.fixture(autouse=True)
def _no_edition_scopes() -> "Iterator[None]":
    """What an unextended build resolves, whichever build runs this; a test that wants a scope injects its own."""
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[])):
        yield


@pytest.fixture(autouse=True)
def _fresh_memo() -> None:
    from app.modules.retrieval import selection_scope

    selection_scope._memo.clear()


async def _inside(shape: str, filters: dict[str, Any]) -> set[str]:
    from app.harness.knowledge.scope_overlay import published_within_scope
    from app.modules.retrieval import selection_scope

    selection_scope._memo.clear()
    with patch("app.harness.knowledge.service.KnowledgePublications.enabled", AsyncMock(return_value=True)):
        return await published_within_scope({"filters": filters}, _published_world(shape), sw.USER_KEY, sw.ORG, IDS)


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("filters", FILTERS, ids=range(len(FILTERS)))
async def test_published_hits_are_the_same_without_the_extension_point_and_the_lookup_is_never_called(shape, filters) -> None:
    counter = AsyncMock(return_value={})
    with patch.object(edition_services, "row_ancestors", counter):
        got = await _inside(shape, filters)
    with patch.object(gdp, "with_ancestors", AsyncMock(side_effect=lambda g, o, rows, scopes: rows)):
        bypassed = await _inside(shape, filters)
    assert got == bypassed
    assert counter.await_count == 0


class Above:
    needs_ancestors = True

    def admits(self, row) -> bool:
        return "folder-x" in row.get("ancestorIds", ())


async def test_a_scope_that_asks_gets_one_batched_lookup_for_the_publications_path() -> None:
    graph = _published_world("neo4j")
    lookup = AsyncMock(return_value={sw.REC_B: ["folder-x"]})
    with patch.object(edition_services, "row_ancestors", lookup):
        inside = await within_scopes_by_place(graph, sw.ORG, [Above()], [sw.REC_B, sw.REC_G2, sw.REC_IN])
    assert inside == {sw.REC_B}
    assert lookup.await_count == 1
    assert {r["id"] for r in lookup.await_args.args[2]} == {sw.REC_B, sw.REC_G2, sw.REC_IN}
