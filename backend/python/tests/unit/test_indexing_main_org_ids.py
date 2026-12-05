"""The organisations the indexing service's per-org passes walk: every org, never an external organization inside one."""
from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from app import indexing_main

if TYPE_CHECKING:
    import pytest

ORG = "6b0f2f802af2d522a4e72685"
# An external organization (an account a connector files under ORG) has a uuid5 id and lives inside ORG.
EXTERNAL = "0005eb0c-7a10-5a02-a43f-b6bce9eefcfe"


class _Graph:
    def __init__(self) -> None:
        self.asked_external = 0

    async def get_all_orgs(self, *, active: bool = True, is_external: bool = False, raise_on_error: bool = False) -> list[dict]:
        if is_external:
            self.asked_external += 1
            return [{"_key": EXTERNAL, "isExternal": True, "parentOrgId": ORG, "isActive": True}]
        return [{"_key": ORG, "isActive": True}]


async def test_the_per_org_passes_walk_the_org_and_not_its_external_organizations() -> None:
    assert await indexing_main._all_org_ids(_Graph()) == [ORG]  # type: ignore[arg-type]


async def test_the_deleted_org_list_does_not_read_external_organizations() -> None:
    graph = _Graph()
    assert await indexing_main._deleted_org_ids(graph, MagicMock()) == set()  # type: ignore[arg-type]
    assert graph.asked_external == 0


async def test_points_repair_runs_for_the_org_and_never_for_an_external_organization(monkeypatch: pytest.MonkeyPatch) -> None:
    """On PostgreSQL an external organization's node is invisible under its own id, so a pass for it read as a deleted org
    and logged "points repair skipped" once per external organization on every tick."""
    seen: list[str] = []

    async def repair(**kwargs: object) -> None:
        seen.append(str(kwargs["org_id"]))

    monkeypatch.setattr(indexing_main, "repair_completed_without_points", repair)
    graph = _Graph()
    await indexing_main._repair_records_without_points(
        app_container=SimpleNamespace(config_service=MagicMock),  # type: ignore[arg-type]
        graph_provider=graph,  # type: ignore[arg-type]
        pipeline=MagicMock(),
        producer=MagicMock(),
        run_coordination=MagicMock(),
        org_ids=await indexing_main._all_org_ids(graph),  # type: ignore[arg-type]
        deleted_orgs=await indexing_main._deleted_org_ids(graph, MagicMock()),  # type: ignore[arg-type]
        logger=MagicMock(),
    )
    assert seen == [ORG]
