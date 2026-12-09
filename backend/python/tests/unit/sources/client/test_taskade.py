"""The Taskade client and endpoint wrapper against httpx.MockTransport: auth, requests, answers and retries."""

from collections.abc import Callable

import httpx
import pytest

from app.sources.client.http import http_resilient_transport
from app.sources.client.http.http_resilient_transport import ResilientHTTPTransport
from app.sources.client.resilience import ResiliencePolicy
from app.sources.client.taskade.taskade import (
    TASKADE_API_BASE_URL,
    TaskadeClient,
    TaskadeTokenConfig,
)
from app.sources.external.taskade.taskade import TaskadeDataSource

TOKEN = "tskdp_secret"
Handler = Callable[[httpx.Request], httpx.Response]


class _Config:
    def __init__(self, config: dict) -> None:
        self.config = config
        self.paths: list[str] = []

    async def get_config(self, path: str, *args: object, **kwargs: object) -> dict:
        self.paths.append(path)
        return self.config


def _data_source(handler: Handler) -> tuple[TaskadeDataSource, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = TaskadeClient.build_with_config(TaskadeTokenConfig(token=TOKEN))
    http = client.get_client()
    http.client = httpx.AsyncClient(transport=httpx.MockTransport(record), headers=http.headers)
    return TaskadeDataSource(client), seen


class TestBuild:
    @pytest.mark.asyncio
    async def test_reads_the_token_of_the_instance(self) -> None:
        config = _Config({"auth": {"authType": "API_TOKEN", "apiToken": f" {TOKEN} "}})
        client = await TaskadeClient.build_from_services(None, config, "conn-1")  # type: ignore[arg-type]

        assert config.paths == ["/services/connectors/conn-1/config"]
        http = client.get_client()
        assert http.headers["Authorization"] == f"Bearer {TOKEN}"
        assert http.get_base_url() == TASKADE_API_BASE_URL == "https://www.taskade.com/api/v1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("auth", [{}, {"authType": "API_TOKEN", "apiToken": "  "}, {"authType": "OAUTH"}])
    async def test_refuses_settings_without_a_token(self, auth: dict) -> None:
        with pytest.raises(ValueError):
            await TaskadeClient.build_from_services(None, _Config({"auth": auth}), "conn-1")  # type: ignore[arg-type]


class TestEndpoints:
    @pytest.mark.asyncio
    async def test_task_pages_send_the_cursor(self) -> None:
        source, seen = _data_source(lambda r: httpx.Response(200, json={
            "ok": True, "items": [{"id": "t1"}], "hasMore": False, "nextCursor": None,
        }))

        first = await source.list_project_tasks("p1")
        await source.list_project_tasks("p1", after="t9")

        assert first.success and first.data["items"] == [{"id": "t1"}]
        assert str(seen[0].url) == f"{TASKADE_API_BASE_URL}/projects/p1/tasks?limit=1000"
        assert seen[1].url.params["after"] == "t9"
        assert seen[0].method == "GET" and seen[0].headers["authorization"] == f"Bearer {TOKEN}"

    @pytest.mark.asyncio
    async def test_each_listing_route(self) -> None:
        source, seen = _data_source(lambda r: httpx.Response(200, json={"ok": True, "items": []}))
        await source.list_workspaces()
        await source.list_workspace_folders("ws1")
        await source.list_folder_projects("f1")
        await source.get_task_note("p1", "t1")

        assert [r.url.path for r in seen] == [
            "/api/v1/workspaces",
            "/api/v1/workspaces/ws1/folders",
            "/api/v1/folders/f1/projects",
            "/api/v1/projects/p1/tasks/t1/note",
        ]

    @pytest.mark.asyncio
    async def test_an_error_keeps_the_vendor_code_message_and_wait(self) -> None:
        source, _ = _data_source(lambda r: httpx.Response(429, headers={"Retry-After": "12"}, json={
            "ok": False, "code": "TOO_MANY_REQUESTS", "message": "Slow down", "statusMessage": "Too Many Requests",
        }))

        response = await source.list_workspaces()

        assert not response.success and response.status == 429
        assert response.retry_after == "12"
        assert response.describe() == "TOO_MANY_REQUESTS: Slow down (HTTP 429)"

    @pytest.mark.asyncio
    async def test_an_answer_that_is_not_json_is_not_a_success(self) -> None:
        source, _ = _data_source(lambda r: httpx.Response(200, text="<html>login</html>"))

        response = await source.list_workspaces()

        assert not response.success and response.describe() == "the answer was not a JSON object (HTTP 200)"


class TestResilience:
    @pytest.mark.asyncio
    async def test_a_rate_limited_call_waits_and_is_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        answers = iter([
            httpx.Response(429, headers={"Retry-After": "3"}, json={"ok": False, "code": "TOO_MANY_REQUESTS"}),
            httpx.Response(200, json={"ok": True, "items": [{"id": "ws1", "name": "Team"}]}),
        ])
        slept: list[float] = []

        async def send(self: object, request: httpx.Request) -> httpx.Response:
            return next(answers)

        async def instant(delay: float) -> None:
            slept.append(delay)

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
        monkeypatch.setattr(http_resilient_transport.asyncio, "sleep", instant)
        policy = ResiliencePolicy(max_retries=3, base_delay=2.0, max_delay=60.0)
        client = TaskadeClient.build_with_config(TaskadeTokenConfig(token=TOKEN), policy)
        http = client.get_client()
        http.client = httpx.AsyncClient(transport=ResilientHTTPTransport(policy), headers=http.headers)

        response = await TaskadeDataSource(client).list_workspaces()

        assert response.success and response.data["items"][0]["id"] == "ws1"
        assert slept and slept[0] >= 3
