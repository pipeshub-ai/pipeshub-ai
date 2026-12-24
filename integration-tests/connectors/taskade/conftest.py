# pyright: ignore-file

"""Taskade connector fixtures.

Taskade is a cloud service, so this suite needs an account. It skips when ``TASKADE_TEST_API_TOKEN`` is absent; see
``taskade_source_helper`` for the account it expects. No CI shard selects it: run it by hand with ``-m taskade``, or
pick ``taskade`` in *Run workflow* on ``integration-tests.yml``.
"""

import os
import uuid
from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass

import pytest
import pytest_asyncio
from connectors.taskade.taskade_source_helper import TOKEN_ENV, TaskadeSource
from helper.connector_lifecycle import destructor
from helper.graph_provider import GraphProviderProtocol
from helper.graph_provider_utils import wait_until_graph_condition
from helper.source_credentials import missing_env, source_unavailable
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

ALPHA, BETA = "PipesHub IT Alpha", "PipesHub IT Beta"
# The connector keeps to one request every two seconds and reads the whole workspace, so a full account needs longer.
SYNC_TIMEOUT_SEC = int(os.getenv("TASKADE_TEST_SYNC_TIMEOUT_SEC", "900"))


@dataclass
class TaskadeSeed:
    """What this run wrote in Taskade: Alpha has a nested, a completed and an annotated task, Beta one task."""

    run: str
    alpha: str
    beta: str
    noted_task: str

    @property
    def plan(self) -> str:
        return f"Plan the launch {self.run}"

    @property
    def done(self) -> str:
        return f"Book the café für Montag {self.run}"

    @property
    def note(self) -> str:
        return f"Ask finance first {self.run}"

    @property
    def beta_task(self) -> str:
        return f"Write the post {self.run}"


@pytest.fixture(scope="session")
def taskade_source() -> Generator[TaskadeSource, None, None]:
    if missing_env([TOKEN_ENV]):
        source_unavailable("Taskade test account not configured", secrets=[TOKEN_ENV])
    source = TaskadeSource(os.environ[TOKEN_ENV])
    try:
        source.open_workspace()
        yield source
    finally:
        source.close()


@pytest.fixture(scope="module")
def taskade_seed(taskade_source: TaskadeSource) -> Generator[TaskadeSeed, None, None]:
    projects = {title: taskade_source.project(title) for title in (ALPHA, BETA)}
    try:
        seed = TaskadeSeed(run=f"it{uuid.uuid4().hex[:8]}", alpha=projects[ALPHA], beta=projects[BETA], noted_task="")
        seed.noted_task = taskade_source.add_task(seed.alpha, seed.plan)
        taskade_source.set_note(seed.alpha, seed.noted_task, seed.note)
        taskade_source.complete_task(seed.alpha, taskade_source.add_task(seed.alpha, seed.done, seed.noted_task))
        taskade_source.add_task(seed.beta, seed.beta_task)
        yield seed
    finally:
        for title, project_id in projects.items():
            taskade_source.clear(project_id, title)


async def start_connector(
    client: PipeshubClient, graph: GraphProviderProtocol, source: TaskadeSource, seed: TaskadeSeed
) -> str:
    """A connector limited to the suite's workspace, once its first sync wrote both projects."""
    connector_id = client.create_connector(
        connector_type="Taskade",
        instance_name=f"taskade-it-{uuid.uuid4().hex[:8]}",
        scope="personal",
        config={
            "auth": {"authType": "API_TOKEN", "apiToken": os.environ[TOKEN_ENV]},
            "filters": {"sync": {"values": {
                "space_ids": {"operator": "in", "type": "list", "value": [source.workspace_id]},
            }}},
        },
        auth_type="API_TOKEN",
    ).connector_id
    try:
        client.toggle_sync(connector_id, enable=True)

        async def _synced() -> bool:
            return all([await graph.get_record_by_external_id(connector_id, project) for project in (seed.alpha, seed.beta)])

        await wait_until_graph_condition(
            connector_id, check=_synced, timeout=SYNC_TIMEOUT_SEC, description="first Taskade sync",
        )
    except BaseException:
        await remove_connector(client, graph, connector_id)
        raise
    return connector_id


async def remove_connector(client: PipeshubClient, graph: GraphProviderProtocol, connector_id: str) -> None:
    """Delete the connector. The seed fixture clears the source, so there is no run folder to clear here."""
    await destructor(None, client, graph, {"connector_id": connector_id, "resource_name": ""}, connector_type="Taskade")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def taskade_connector(
    taskade_source: TaskadeSource,
    taskade_seed: TaskadeSeed,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[str, None]:
    connector_id = await start_connector(pipeshub_client, graph_provider, taskade_source, taskade_seed)
    yield connector_id
    await remove_connector(pipeshub_client, graph_provider, connector_id)
