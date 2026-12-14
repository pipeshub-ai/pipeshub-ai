"""Deleting an agent, an agent template or a project: gone at once for people, erased for good after the grace window.

An agent delete marks the agent deleted (it leaves every list at once) and, for a service-account agent, removes the
agent's own toolset sign-ins in the same request. The janitor's ``agentPurge`` then removes the agent node, and any
deleted template, once the grace window has passed. A project delete marks the project and its chats deleted;
``projectPurge`` removes the project after the grace window and ``conversationPurge`` erases its chats after theirs.

The stack shortens the grace window and the task intervals (``DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS``,
``JANITOR_*_INTERVAL_SECONDS`` in the integration Compose files). The purges are dry runs by default; each test turns
on the ones it checks and puts the setting back.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from bson import ObjectId
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]
from pymongo import MongoClient

from helper.config import MONGO_DB_NAME, MONGO_URI
from helper.data_retention import janitor_task, retention_changed, wait_for
from helper.feature_flags import feature_flag
from helper.graph_provider import GraphProviderProtocol  # type: ignore[import-not-found]

pytestmark = [pytest.mark.integration, pytest.mark.cleanup]

PURGE_TIMEOUT_SEC = int(os.getenv("AGENT_PROJECT_PURGE_IT_TIMEOUT", "600"))
AGENTS = "/api/v1/agents"
AGENT_INSTANCES = "agentInstances"
AGENT_TEMPLATES = "agentTemplates"
LIVE = {"enabled": True, "dryRun": False}
JIRA_DC = "jiradatacenter"


def _ok(resp: Any, what: str) -> dict[str, Any]:  # noqa: ANN401
    assert resp.status_code in (200, 201), f"{what}: {resp.status_code} {resp.text[:300]}"
    return resp.json()


def _key(doc: dict[str, Any]) -> str:
    return str(doc.get("_key") or doc.get("id") or "")


def _has_run(client: PipeshubClient, task: str) -> None:
    """A purge only takes deletes made after its first run, so the test deletes after that run."""
    wait_for(lambda: (janitor_task(client, task) or {}).get("lastRunAt"), f"the janitor's first {task} run",
             timeout=300, interval=10)


async def _until(check: Callable[[], Awaitable[bool]], what: str, timeout: float = PURGE_TIMEOUT_SEC) -> None:
    deadline = time.monotonic() + timeout
    while not await check():
        assert time.monotonic() < deadline, f"timed out after {timeout}s waiting for {what}"
        await asyncio.sleep(10)


def _create_agent(client: PipeshubClient, name: str, **fields: Any) -> str:  # noqa: ANN401
    body = _ok(client.request("POST", f"{AGENTS}/create", json={"name": name, **fields}), "creating an agent")
    key = _key(body.get("agent") or {})
    assert key, f"the agent create answered no key: {body}"
    return key


def _listed_agents(client: PipeshubClient, name: str, *, deleted: bool) -> set[str]:
    params = {"search": name, "isDeleted": "true" if deleted else "false"}
    body = _ok(client.request("GET", f"{AGENTS}/", params=params), "listing agents")
    return {_key(a) for a in body.get("agents") or []}


@pytest.mark.asyncio(loop_scope="session")
async def test_a_deleted_agent_leaves_the_lists_at_once_and_the_graph_after_the_grace_window(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    client = pipeshub_client
    _has_run(client, "agentPurge")
    name = f"it-purge-{uuid.uuid4().hex[:8]}"
    agent = _create_agent(client, name)
    deleted = False
    try:
        _ok(client.request("DELETE", f"{AGENTS}/{agent}"), f"deleting agent {agent}")
        deleted = True
        assert agent not in _listed_agents(client, name, deleted=False), "the deleted agent is still in the agent list"
        assert agent in _listed_agents(client, name, deleted=True), "the deleted agent is not in the deleted list"
        doc = await graph_provider.get_document(agent, AGENT_INSTANCES)
        assert doc and doc.get("isDeleted") is True, f"the delete did not soft-delete the agent node: {doc}"

        with retention_changed(client, tasks={"agentPurge": LIVE}):
            async def gone() -> bool:
                return await graph_provider.get_document(agent, AGENT_INSTANCES) is None
            await _until(gone, f"agentPurge to remove agent {agent} from the graph")
    finally:
        if not deleted:
            client.request("DELETE", f"{AGENTS}/{agent}")


@pytest.mark.asyncio(loop_scope="session")
async def test_a_deleted_template_is_purged_after_the_grace_window(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    client = pipeshub_client
    _has_run(client, "agentPurge")
    body = _ok(client.request("POST", f"{AGENTS}/template/create", json={
        "name": f"it-template-{uuid.uuid4().hex[:8]}", "description": "purge test", "systemPrompt": "Answer briefly.",
    }), "creating an agent template")
    template = _key(body.get("template") or {})
    assert template, f"the template create answered no key: {body}"
    deleted = False
    try:
        _ok(client.request("DELETE", f"{AGENTS}/template/{template}"), f"deleting template {template}")
        deleted = True
        listed = _ok(client.request("GET", f"{AGENTS}/template/list"), "listing templates").get("templates") or []
        assert template not in {_key(t) for t in listed}, "the deleted template is still listed"
        doc = await graph_provider.get_document(template, AGENT_TEMPLATES)
        assert doc and doc.get("isDeleted") is True, f"the delete did not soft-delete the template node: {doc}"

        with retention_changed(client, tasks={"agentPurge": LIVE}):
            async def gone() -> bool:
                return await graph_provider.get_document(template, AGENT_TEMPLATES) is None
            await _until(gone, f"agentPurge to remove template {template} from the graph")
    finally:
        if not deleted:
            client.request("DELETE", f"{AGENTS}/template/{template}")


def test_deleting_a_service_agent_revokes_its_toolset_sign_ins_at_once(pipeshub_client: PipeshubClient) -> None:
    client = pipeshub_client
    made = client.request("POST", "/api/v1/toolsets/instances", json={
        "instanceName": f"it-agent-creds-{uuid.uuid4().hex[:8]}", "toolsetType": JIRA_DC, "authType": "API_TOKEN",
        "authConfig": {"baseUrl": "http://jira.invalid"}, "baseUrl": "http://jira.invalid",
    })
    if made.status_code == 403:
        pytest.skip(f"this client may not create a toolset instance: {made.text[:200]}")
    instance = str((_ok(made, "creating a toolset instance").get("instance") or {}).get("_id") or "")
    assert instance, f"the toolset instance create answered no id: {made.text[:300]}"
    agent = _create_agent(client, f"it-service-{uuid.uuid4().hex[:8]}", isServiceAccount=True)
    deleted = False
    try:
        signed_in = _ok(client.request(
            "POST", f"/api/v1/toolsets/agents/{agent}/instances/{instance}/authenticate",
            json={"auth": {"apiToken": "it-not-a-real-token"}},
        ), "saving the service agent's toolset sign-in")
        assert signed_in.get("isAuthenticated") is True, signed_in

        answer = _ok(client.request("DELETE", f"{AGENTS}/{agent}"), f"deleting service agent {agent}")
        deleted = True
        assert (answer.get("deleted") or {}).get("toolsetCredentials") == 1, (
            f"the delete did not remove the agent's one toolset sign-in: {answer}")
    finally:
        if not deleted:
            client.request("DELETE", f"{AGENTS}/{agent}")
        client.request("DELETE", f"/api/v1/toolsets/instances/{instance}")


@pytest.mark.xdist_group("projects")
def test_a_deleted_project_is_purged_with_its_chats(pipeshub_client: PipeshubClient) -> None:
    client = pipeshub_client
    _has_run(client, "projectPurge")
    mongo = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
    db = mongo[MONGO_DB_NAME]
    project = ""
    deleted = False
    try:
        with feature_flag(client, "ENABLE_PROJECTS", True):
            # The API reads the flag through a short cache.
            wait_for(lambda: client.request("GET", "/api/v1/projects?limit=1").status_code == 200,
                     "Projects to be on", timeout=30, interval=1)
            body = _ok(client.request("POST", "/api/v1/projects", json={"name": f"it-purge-{uuid.uuid4().hex[:8]}"}),
                       "creating a project")
            project = str((body.get("project") or {}).get("_id") or "")
            assert project, f"the project create answered no id: {body}"
            _ok(client.request("POST", "/api/v1/conversations/stream", json={
                "query": "Reply with OK.", "chatMode": "internal_search", "projectId": project,
            }, timeout=300), "starting a chat in the project")
            chats = _ok(client.request("GET", f"/api/v1/projects/{project}/conversations"),
                        "listing the project's chats").get("conversations") or []
            chat = str(chats[0]["_id"]) if chats else ""
            assert chat, "the chat started in the project is not listed in it"

            _ok(client.request("DELETE", f"/api/v1/projects/{project}"), f"deleting project {project}")
            deleted = True
            assert client.request("GET", f"/api/v1/projects/{project}").status_code == 404, (
                "the deleted project can still be opened")

        stored = db.projects.find_one({"_id": ObjectId(project)})
        assert stored and stored.get("isDeleted") is True, f"the project was not soft-deleted in MongoDB: {stored}"
        session = db.chatSessions.find_one({"_id": ObjectId(chat)})
        assert session and session.get("isDeleted") is True, f"the project delete left its chat live: {session}"

        with retention_changed(client, tasks={"projectPurge": LIVE, "conversationPurge": LIVE}):
            wait_for(lambda: db.projects.find_one({"_id": ObjectId(project)}) is None,
                     f"projectPurge to remove project {project}", timeout=PURGE_TIMEOUT_SEC, interval=10)
            wait_for(lambda: db.chatSessions.find_one({"_id": ObjectId(chat)}) is None,
                     f"conversationPurge to erase the project's chat {chat}", timeout=PURGE_TIMEOUT_SEC, interval=10)
    finally:
        if project and not deleted:
            with feature_flag(client, "ENABLE_PROJECTS", True):
                client.request("DELETE", f"/api/v1/projects/{project}")
        mongo.close()
