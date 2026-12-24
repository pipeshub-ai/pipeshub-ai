# pyright: ignore-file

"""
Taskade Connector – Integration Tests
=====================================

Tests receive a connector via the ``taskade_connector`` fixture (conftest.py), which writes this run's tasks in two
projects of a real Taskade account, creates the connector limited to their workspace, and waits for the first sync.

Test cases:
  TC-SYNC-001   — First sync: the workspace group, and one Markdown record per project under it
  TC-STREAM-001 — A project streams its tasks nested, the completed one marked, with the note under its task
  TC-INCR-001   — A sync with no change at the source keeps the records and their revisions
  TC-INCR-002   — An edited note changes that project's revision only, and its record is not duplicated
  TC-FULL-001   — A full sync keeps every record it wrote
  TC-AUTH-001   — A rejected token turns nothing on and loses nothing; the right token syncs again
  TC-LIFE-001   — Deleting the connector removes its records, and a new one syncs without duplicates

The shared scenario matrix is not plugged in: it needs a new item per scenario and a delete, and the API cannot delete
a project.
"""

import os
import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from connectors.taskade.conftest import (  # noqa: E402
    ALPHA,
    BETA,
    SYNC_TIMEOUT_SEC,
    TaskadeSeed,
    remove_connector,
    start_connector,
)
from connectors.taskade.taskade_source_helper import (  # noqa: E402
    TOKEN_ENV,
    TaskadeSource,
)
from helper.graph_provider import GraphProviderProtocol  # noqa: E402
from helper.graph_provider_utils import (  # noqa: E402
    wait_for_sync_completion,
    wait_until_graph_condition,
)
from helper.storage_incremental import restart_sync  # noqa: E402
from pipeshub_client import (  # type: ignore[import-not-found]  # noqa: E402
    PipeshubClient,
    PipeshubClientError,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.taskade,
    pytest.mark.asyncio(loop_scope="session"),
]


async def _record(graph: GraphProviderProtocol, connector_id: str, project_id: str) -> Any:
    record = await graph.get_record_by_external_id(connector_id, project_id)
    assert record is not None, f"project {project_id} is not in the graph"
    return record


async def _state(graph: GraphProviderProtocol, connector_id: str, seed: TaskadeSeed) -> dict[str, tuple[str, str]]:
    """Each project's record id and revision."""
    records = {project: await _record(graph, connector_id, project) for project in (seed.alpha, seed.beta)}
    return {project: (record.id, record.external_revision_id) for project, record in records.items()}


async def _sync(client: PipeshubClient, graph: GraphProviderProtocol, connector_id: str) -> int:
    return await wait_for_sync_completion(client, graph, connector_id, timeout=SYNC_TIMEOUT_SEC)


@pytest.mark.order(1)
async def test_tc_sync_001_first_sync(
    taskade_connector: str, taskade_seed: TaskadeSeed, taskade_source: TaskadeSource,
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    await _sync(pipeshub_client, graph_provider, taskade_connector)
    group = await graph_provider.get_record_group_by_external_id(taskade_connector, taskade_source.workspace_id)
    assert group is not None and group.name == taskade_source.workspace_name

    for project_id, title in ((taskade_seed.alpha, ALPHA), (taskade_seed.beta, BETA)):
        record = await _record(graph_provider, taskade_connector, project_id)
        assert record.record_name == title
        assert record.mime_type == "text/markdown"
        assert record.weburl == f"https://www.taskade.com/d/{project_id}"
        assert record.external_record_group_id == taskade_source.workspace_id
    await graph_provider.assert_no_orphan_records(taskade_connector, max_orphans=0)


@pytest.mark.order(2)
async def test_tc_stream_001_tasks_and_note(
    taskade_connector: str, taskade_seed: TaskadeSeed, pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> None:
    alpha = await _record(graph_provider, taskade_connector, taskade_seed.alpha)
    assert pipeshub_client.stream_record(alpha.id, timeout=120).content.decode() == (
        f"# {ALPHA}\n\n- {taskade_seed.plan}\n\n  {taskade_seed.note}\n\n  - [x] {taskade_seed.done}\n"
    )


@pytest.mark.order(3)
async def test_tc_incr_001_nothing_changed(
    taskade_connector: str, taskade_seed: TaskadeSeed, pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> None:
    before = await _state(graph_provider, taskade_connector, taskade_seed)
    count = await graph_provider.count_records(taskade_connector)
    restart_sync(pipeshub_client, taskade_connector)

    assert await _sync(pipeshub_client, graph_provider, taskade_connector) == count
    assert await _state(graph_provider, taskade_connector, taskade_seed) == before


@pytest.mark.order(4)
async def test_tc_incr_002_an_edited_note(
    taskade_connector: str, taskade_seed: TaskadeSeed, taskade_source: TaskadeSource,
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    before = await _state(graph_provider, taskade_connector, taskade_seed)
    count = await graph_provider.count_records(taskade_connector)
    edited = f"Finance agreed {taskade_seed.run}"
    taskade_source.set_note(taskade_seed.alpha, taskade_seed.noted_task, edited)
    restart_sync(pipeshub_client, taskade_connector)

    async def _changed() -> bool:
        record = await _record(graph_provider, taskade_connector, taskade_seed.alpha)
        return record.external_revision_id != before[taskade_seed.alpha][1]

    await wait_until_graph_condition(
        taskade_connector, check=_changed, timeout=SYNC_TIMEOUT_SEC, description="the edited note",
    )
    assert await _sync(pipeshub_client, graph_provider, taskade_connector) == count
    after = await _state(graph_provider, taskade_connector, taskade_seed)
    assert after[taskade_seed.alpha][0] == before[taskade_seed.alpha][0]
    assert after[taskade_seed.beta] == before[taskade_seed.beta]
    body = pipeshub_client.stream_record(after[taskade_seed.alpha][0], timeout=120).content.decode()
    assert edited in body and taskade_seed.note not in body


@pytest.mark.order(5)
async def test_tc_full_001_full_sync_keeps_records(
    taskade_connector: str, taskade_seed: TaskadeSeed, pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> None:
    before = await _state(graph_provider, taskade_connector, taskade_seed)
    count = await graph_provider.count_records(taskade_connector)
    pipeshub_client.resync_connector(taskade_connector, full_sync=True)

    assert await _sync(pipeshub_client, graph_provider, taskade_connector) == count
    assert await _state(graph_provider, taskade_connector, taskade_seed) == before
    await graph_provider.assert_no_orphan_records(taskade_connector, max_orphans=0)


@pytest.mark.order(6)
async def test_tc_auth_001_rejected_token(
    taskade_connector: str, taskade_seed: TaskadeSeed, pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> None:
    before = await _state(graph_provider, taskade_connector, taskade_seed)

    def _save_token(token: str) -> None:
        pipeshub_client.update_connector_config(
            taskade_connector, {"auth": {"authType": "API_TOKEN", "apiToken": token}},
        )

    pipeshub_client.toggle_sync(taskade_connector, enable=False)
    _save_token("tskdp_not_a_token")
    try:
        with pytest.raises(PipeshubClientError):
            pipeshub_client.toggle_sync(taskade_connector, enable=True)
        assert await _state(graph_provider, taskade_connector, taskade_seed) == before
    finally:
        _save_token(os.environ[TOKEN_ENV])
    pipeshub_client.toggle_sync(taskade_connector, enable=True)
    await _sync(pipeshub_client, graph_provider, taskade_connector)
    assert await _state(graph_provider, taskade_connector, taskade_seed) == before


@pytest.mark.order(7)
async def test_tc_life_001_delete_and_add_again(
    taskade_seed: TaskadeSeed, taskade_source: TaskadeSource, pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> None:
    first = await start_connector(pipeshub_client, graph_provider, taskade_source, taskade_seed)
    try:
        count = await _sync(pipeshub_client, graph_provider, first)
    finally:
        await remove_connector(pipeshub_client, graph_provider, first)
    await graph_provider.assert_all_records_cleaned(first)

    second = await start_connector(pipeshub_client, graph_provider, taskade_source, taskade_seed)
    try:
        assert await _sync(pipeshub_client, graph_provider, second) == count
        names = await graph_provider.fetch_record_names(second)
        assert names.count(ALPHA) == 1 and names.count(BETA) == 1
    finally:
        await remove_connector(pipeshub_client, graph_provider, second)
