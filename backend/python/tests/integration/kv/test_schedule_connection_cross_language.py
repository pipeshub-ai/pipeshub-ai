"""A schedule names a connection, and only a person who may use it keeps it. This runs Node's lookup of the connection
against the Python route over HTTP. The address comes from the same setting as in production, and a second server without
the route answers 403, so a lookup sent to the wrong address fails.

Needs no store. Node runs tests/helpers/schedule-connection-driver.ts from backend/nodejs/apps with its node_modules
installed."""
import json
import os
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import uvicorn
from dependency_injector import providers
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import app.api.routes.toolsets as toolsets
from app.edition_containers import ConnectorAppContainer

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

NODE_APPS = Path(__file__).resolve().parents[4] / "nodejs" / "apps"
PEOPLE = {"Bearer alice": "alice", "Bearer bob": "bob"}
ORG_JIRA = {"_id": "inst-org", "orgId": "org-1", "toolsetType": "jira", "instanceName": "Acme", "authType": "API_TOKEN"}
ALICES = {"_id": "inst-alice", "orgId": "org-1", "toolsetType": "google_drive", "instanceName": "Mine",
          "authType": "API_TOKEN", "scope": "personal", "createdBy": "alice"}


class _Store:
    async def get_config(self, path: str, default: object = None, **_: object) -> object:
        return [ORG_JIRA] if path == toolsets._get_instances_path("org-1") else default


async def _personal(_config: object, _org: str, user_id: str, instance_id: str) -> dict | None:
    return ALICES if (user_id, instance_id) == ("alice", "inst-alice") else None


def _connectors() -> FastAPI:
    api = FastAPI()

    @api.middleware("http")
    async def signed_in(request: Request, call_next):  # noqa: ANN202
        user = PEOPLE.get(request.headers.get("authorization", ""))
        if user is None:
            return JSONResponse({"detail": "not signed in"}, status_code=401)
        request.state.user = {"userId": user, "orgId": "org-1", "role": "member"}
        return await call_next(request)

    api.include_router(toolsets.router)
    registry = MagicMock()
    registry.get_toolset_metadata.return_value = {}
    api.state.toolset_registry = registry
    return api


def _never_wired() -> FastAPI:
    api = FastAPI()
    api.add_api_route("/{path:path}", lambda path: JSONResponse({"detail": "Actions are disabled"}, status_code=403))
    return api


def _serve(api: FastAPI) -> tuple[uvicorn.Server, str]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(api, log_level="warning"))
    threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True).start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    return server, f"http://127.0.0.1:{sock.getsockname()[1]}"


@pytest.fixture
def services() -> Iterator[tuple[str, str]]:
    container = ConnectorAppContainer()
    container.config_service.override(providers.Object(_Store()))
    container.wire(modules=["app.api.routes.toolsets"])
    with patch.object(toolsets, "_check_user_is_admin", AsyncMock(return_value=False)), \
         patch.object(toolsets.toolset_store, "get_personal_instance", _personal):
        connectors, connectors_url = _serve(_connectors())
        other, other_url = _serve(_never_wired())
        try:
            yield connectors_url, other_url
        finally:
            connectors.should_exit = other.should_exit = True
            container.unwire()


def _node(config: dict[str, str], asks: list[list[str]]) -> list[object]:
    r = subprocess.run(["npx", "ts-node", "tests/helpers/schedule-connection-driver.ts", json.dumps(config), json.dumps(asks)],
                       cwd=NODE_APPS, capture_output=True, text=True, timeout=300,
                       env={**os.environ, "TS_NODE_PROJECT": "tsconfig.test.json", "TS_NODE_TRANSPILE_ONLY": "1"})
    assert r.returncode == 0, r.stderr[-2000:]
    lines = [line for line in r.stdout.splitlines() if line.startswith("ACCESS_RESULT ")]
    assert len(lines) == 1, r.stdout[-2000:]
    return json.loads(lines[0].removeprefix("ACCESS_RESULT "))


def test_connector_service_is_asked_about_a_schedules_connection(services: tuple[str, str]) -> None:
    connectors, other = services
    config = {"connectorBackend": connectors, "aiBackend": other}
    asks = [
        ["Bearer alice", "jira", "inst-org"],
        ["Bearer bob", "jira", "inst-org"],
        ["Bearer alice", "googledrive", "inst-alice"],
        ["Bearer bob", "googledrive", "inst-alice"],  # another person's: as one that does not exist
        ["Bearer bob", "jira", "inst-nowhere"],
        ["Bearer alice", "slack", "inst-org"],  # a connection of another app
        ["Bearer nobody", "jira", "inst-org"],
    ]
    assert _node(config, asks) == [True, True, True, False, False, False, "ConnectionUncheckedError"]


def test_connector_service_that_cannot_be_reached_is_not_a_no(services: tuple[str, str]) -> None:
    _, other = services
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        down = f"http://127.0.0.1:{closed.getsockname()[1]}"
    assert _node({"connectorBackend": down, "aiBackend": other}, [["Bearer alice", "jira", "inst-org"]]) == [
        "ConnectionUncheckedError"]
