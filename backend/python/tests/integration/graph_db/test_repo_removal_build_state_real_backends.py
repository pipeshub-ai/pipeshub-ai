"""A repository taken out of a connector that stays takes its code-graph build state with it (CG35 S2), on Neo4j,
ArangoDB and PostgreSQL, with the trash off and on. Left behind, the scheduled rebuild asks for the state again and again.

Environment: NEO4J_IT_URI, ARANGO_IT_URL, PG_CORE_URL (see tests/integration/real_graph.py).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from types import SimpleNamespace

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.models.entities import (
    CodeFileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
    WebpageRecord,
)
from app.modules.code_graph.build_state import BuildStateStore, sync_point_key_for
from app.modules.code_graph.deleted_files import SYNC_POINT_TYPE
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import PLATFORM_FLAG_DEFAULTS
from tests.integration.graph_permissions.processor_harness import build_processor
from tests.integration.graph_permissions.write_path_support import _seed_app

pytestmark = pytest.mark.integration


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def store(request, monkeypatch):  # noqa: ANN201
    from tests.integration.real_graph import (
        backend_unavailable,
        connect_arango,
        connect_neo4j,
        connect_postgres,
    )

    log = logging.getLogger("repo-removal-build-state")
    async with contextlib.AsyncExitStack() as cleanup:
        org_id = f"org-cg35-{uuid.uuid4().hex[:10]}"
        if request.param == "postgres":
            graph, _db, org_id = await cleanup.enter_async_context(connect_postgres(log))
        else:
            try:
                graph = await (connect_neo4j(log, monkeypatch) if request.param == "neo4j"
                               else connect_arango(log, "cg35_repo_removal"))
            except Exception as exc:
                backend_unavailable(request.param, exc)
            if (disconnect := getattr(graph, "disconnect", None)) is not None:
                cleanup.push_async_callback(disconnect)
        yield graph, org_id


def _group(org_id: str, connector_id: str, external_id: str, parent: str | None = None) -> RecordGroup:
    return RecordGroup(
        org_id=org_id, name=f"acme/{external_id}", external_group_id=external_id, parent_external_group_id=parent,
        connector_name=Connectors.GITHUB_TEAMS, connector_id=connector_id, group_type=RecordGroupType.REPOSITORY,
    )


@pytest.mark.parametrize("trash", [False, True])
async def test_a_removed_repository_takes_its_build_state_and_leaves_the_others(store, monkeypatch, trash) -> None:
    graph, org_id = store
    monkeypatch.setitem(PLATFORM_FLAG_DEFAULTS, CONFIG.ENABLE_SOFT_DELETE, trash)
    connector_id = f"conn-cg35-{uuid.uuid4().hex[:8]}"
    await _seed_app(SimpleNamespace(provider=graph), connector_id, name="GitHub", app_type=Connectors.GITHUB_TEAMS.value,
                    app_group="GitHub", org=org_id)
    processor, _ = build_processor(graph, org_id)
    gone, gone_code, kept = (_group(org_id, connector_id, "1"), _group(org_id, connector_id, "1-code-repository", "1"),
                             _group(org_id, connector_id, "2"))
    await processor.on_new_record_groups([(g, []) for g in (gone, gone_code, kept)])
    # A record in the removed repository: with the trash on, its groups are kept (marked gone) while it is in the trash.
    await processor.on_new_records([(WebpageRecord(
        org_id=org_id, record_name="page", external_record_id=f"page-{connector_id}", record_type=RecordType.CONFLUENCE_PAGE,
        external_record_group_id="1-code-repository", record_group_type=RecordGroupType.REPOSITORY, version=1,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.GITHUB_TEAMS, connector_id=connector_id,
    ), [])])
    builds = BuildStateStore(graph)
    for g in (gone, gone_code, kept):
        await builds.mark_requested(org_id, connector_id, g.id, 1)

    assert await processor.on_record_group_deleted("1", connector_id)

    async def state(g: RecordGroup) -> dict | None:
        return await graph.get_sync_point(sync_point_key_for(g.id), CollectionNames.SYNC_POINTS.value, raise_on_error=True)

    assert await state(gone) is None and await state(gone_code) is None
    assert await state(kept) is not None
    assert await processor.on_record_group_deleted("2", connector_id)
    assert await state(kept) is None


@pytest.mark.parametrize("trash", [False, True])
async def test_a_removed_repository_leaves_no_deleted_file_sync_points(store, monkeypatch, trash) -> None:
    """Each code file's delete keeps its names for the group's next build; a removed group has none (CG35 review M2).
    A file deleted from a repository that stays keeps its point for that repository's build."""
    graph, org_id = store
    monkeypatch.setitem(PLATFORM_FLAG_DEFAULTS, CONFIG.ENABLE_SOFT_DELETE, trash)
    connector_id = f"conn-cg35m-{uuid.uuid4().hex[:8]}"
    await _seed_app(SimpleNamespace(provider=graph), connector_id, name="GitHub", app_type=Connectors.GITHUB_TEAMS.value,
                    app_group="GitHub", org=org_id)
    processor, _ = build_processor(graph, org_id)
    groups = [_group(org_id, connector_id, "1"), _group(org_id, connector_id, "1-code-repository", "1"),
              _group(org_id, connector_id, "2"), _group(org_id, connector_id, "2-code-repository", "2")]
    await processor.on_new_record_groups([(g, []) for g in groups])
    ids = {repo: str(uuid.uuid4()) for repo in ("1", "2")}
    await processor.on_new_records([(CodeFileRecord(
        id=rid, org_id=org_id, record_name="a.py", record_type=RecordType.CODE_FILE, external_record_id=f"/{repo}/blob/a.py",
        external_record_group_id=f"{repo}-code-repository", version=1, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.GITHUB_TEAMS, connector_id=connector_id, mime_type="text/x-python", extension="py",
        file_path="a.py", language="python", indexing_status=ProgressStatus.COMPLETED.value,
    ), []) for repo, rid in ids.items()])

    async def points(group: RecordGroup) -> list[dict]:
        return await graph.get_nodes_by_filters(
            collection=CollectionNames.SYNC_POINTS.value,
            filters={"orgId": org_id, "recordGroupId": group.id, "syncDataPointType": SYNC_POINT_TYPE},
            raise_on_error=True) or []

    await processor.on_records_deleted_cascade([ids["2"]], connector_id, soft_delete=False)
    assert len(await points(groups[3])) == 1, "a file deleted from a repository that stays keeps its point"
    assert await processor.on_record_group_deleted("1", connector_id)
    assert await points(groups[1]) == [], "the removed repository's deleted-file points go with it"
    assert len(await points(groups[3])) == 1, "another repository's point stays"
