"""The container figures: memory and restarts alone, of one project, on an address where the proxy itself does not answer."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

import pytest

from app.sandbox import docker_proxy_figures as figures_module
from app.sandbox.docker_proxy import (
    DockerApiPolicy,
    DockerSocketProxy,
    figures_asked,
    serve,
)
from app.sandbox.docker_proxy_figures import (
    ContainerFigures,
    memory_in_use,
    serve_figures,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

LABELS = {"com.docker.compose.project": "shop", "com.docker.compose.service": "redis", "secret.label": "label-secret"}


class FakeDocker:
    """Answers as the daemon does, secrets included."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.gone: set[str] = set()
        self.down = False
        # Docker's own words for it: a container that waits for its next try is Running and Restarting.
        self.state: dict[str, dict[str, bool]] = {}
        self.no_process: set[str] = set()

    async def ask(self, path: str) -> tuple[int, Any]:
        self.asked.append(path)
        if self.down:
            raise ConnectionRefusedError("unix:///var/run/docker.sock")
        if path.startswith("/containers/json"):
            return 200, [{"Id": "a1", "Labels": LABELS}, {"Id": "b2", "Labels": LABELS}]
        ident = path.split("/")[2]
        if ident in self.gone:
            return 404, {"message": "no such container"}
        if path.endswith("/json"):
            return 200, {"Name": f"/shop-redis-{ident}", "RestartCount": 3, "State": self.state.get(ident, {"Running": True}), "Config": {"Env": ["REDIS_PASSWORD=env-secret"], "Cmd": ["redis", "--requirepass", "cmd-secret"], "Image": "redis:7", "Hostname": ident}}
        if ident in self.no_process:
            return 200, {"id": ident, "memory_stats": {}}
        return 200, {"memory_stats": {"usage": 900, "limit": 1000, "stats": {"inactive_file": 100}}}


async def test_it_serves_memory_limit_and_restarts_by_service_and_container_and_no_secret() -> None:
    docker = FakeDocker()
    text = await ContainerFigures(docker.ask, "shop").text()
    def labels(ident: str) -> str:
        return (f'compose_project="shop",compose_service="redis",container_name="shop-redis-{ident}",container_id="{ident}",'
                f'container_image_name="redis:7",container_hostname="{ident}"')

    assert f"container_memory_usage_total_bytes{{{labels('a1')}}} 800" in text
    assert f"container_memory_usage_limit_bytes{{{labels('b2')}}} 1000" in text
    assert f"container_restarts_total{{{labels('a1')}}} 3" in text
    assert "secret" not in text
    assert "com.docker.compose.project%3Dshop" in docker.asked[0]
    # No API version: the daemon answers in its own, so none can be refused.
    assert all(path.startswith("/containers/") for path in docker.asked)


async def test_a_container_that_ended_meanwhile_is_left_out_and_the_rest_is_served() -> None:
    docker = FakeDocker()
    docker.gone.add("a1")
    text = await ContainerFigures(docker.ask, "shop").text()
    assert "shop-redis-a1" not in text and "shop-redis-b2" in text


async def test_a_container_in_a_crash_loop_keeps_its_restarts_while_it_waits_for_the_next_try() -> None:
    """Docker says "restarting" for up to a minute between two tries: left out, the restarts would never add up to an alert, and
    the container would read as gone."""
    docker = FakeDocker()
    docker.state["a1"] = {"Running": True, "Restarting": True}
    docker.no_process.add("a1")
    lines = [line for line in (await ContainerFigures(docker.ask, "shop").text()).splitlines() if 'container_id="a1"' in line]
    assert [(line.split("{")[0], line.rsplit(" ", 1)[1]) for line in lines] == [
        ("container_memory_usage_total_bytes", "0"), ("container_memory_usage_limit_bytes", "0"), ("container_restarts_total", "3"),
    ]
    assert "%22status%22%3A%20%5B%22running%22%2C%20%22restarting%22%5D" in docker.asked[0]


@pytest.mark.parametrize("state", [
    {"Running": False, "Status": "exited"}, {"Running": False, "Status": "created"}, {"Running": False, "Dead": True},
    {"Running": True, "Paused": True},
])
async def test_a_container_that_was_stopped_paused_or_never_started_is_left_out(state: dict[str, Any]) -> None:
    """As docker_stats leaves it out, so that "container down" sees it the same way."""
    docker = FakeDocker()
    docker.state["a1"] = state
    text = await ContainerFigures(docker.ask, "shop").text()
    assert "shop-redis-a1" not in text and "shop-redis-b2" in text


async def test_docker_is_asked_once_however_often_the_listener_is() -> None:
    docker, now = FakeDocker(), [0.0]
    figures = ContainerFigures(docker.ask, "shop", lambda: now[0])
    await asyncio.gather(*(figures.text() for _ in range(5)))
    asked = len(docker.asked)
    now[0] = figures_module.KEPT_S
    await figures.text()
    assert (asked, len(docker.asked)) == (5, 10)


def test_memory_in_use_is_what_docker_stats_shows() -> None:
    assert memory_in_use({"memory_stats": {"usage": 100, "stats": {"total_inactive_file": 30}}}) == 70
    assert memory_in_use({"memory_stats": {"usage": 100, "stats": {"inactive_file": 300}}}) == 100
    assert memory_in_use({"memory_stats": {}}) == 0


@pytest.mark.parametrize(("asked", "on"), [(None, False), ("", False), ("false", False), ("Off", False), ("0", False), ("true", True), ("unix:///x", True)])
def test_it_is_off_unless_asked_for(asked: str | None, on: bool) -> None:
    env = {"DOCKER_PROXY_FIGURES_HOST": "container-figures", **({} if asked is None else {"DOCKER_PROXY_FIGURES": asked})}
    assert figures_asked(env) is on
    assert figures_asked({"DOCKER_PROXY_FIGURES": "true"}) is False


@contextlib.asynccontextmanager
async def _listening(docker: FakeDocker, port: int, closed_to: set[str]) -> AsyncIterator[None]:
    task = asyncio.create_task(serve_figures(ContainerFigures(docker.ask, "shop"), "127.0.0.1", port, closed_to))
    async with asyncio.timeout(10):
        while True:
            try:
                _reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                break
            except OSError:
                await asyncio.sleep(0)
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _ask(port: int, request: str) -> str:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request.encode())
    answer = (await asyncio.wait_for(reader.read(), 10)).decode()
    writer.close()
    return answer


async def test_only_the_figures_can_be_had_there_and_the_proxy_is_closed_on_that_address(unused_tcp_port_factory: Any) -> None:  # noqa: ANN401
    docker, port, closed_to = FakeDocker(), unused_tcp_port_factory(), set[str]()
    async with _listening(docker, port, closed_to):
        assert "container_restarts_total" in await _ask(port, "GET /metrics HTTP/1.1\r\nHost: x\r\n\r\n")
        asked = len(docker.asked)
        for request in ("GET /containers/json", "POST /containers/create", "POST /metrics", "GET /containers/a1/json"):
            assert (await _ask(port, f"{request} HTTP/1.1\r\nHost: x\r\n\r\n")).startswith("HTTP/1.1 404")
        assert len(docker.asked) == asked
        assert closed_to == {"127.0.0.1"}
    proxy = DockerSocketProxy(None, "/nowhere.sock", anonymous=DockerApiPolicy(frozenset(), frozenset()))
    proxy.closed_to = closed_to
    own = unused_tcp_port_factory()
    async with await asyncio.start_server(proxy.handle, "127.0.0.1", own):
        answer = ""
        with contextlib.suppress(ConnectionError):  # closed with the request unread: an end or a reset
            answer = await _ask(own, "GET /_ping HTTP/1.1\r\nHost: x\r\n\r\n")
        assert answer == ""


async def test_docker_away_is_an_answer_and_not_the_end_of_the_listener(unused_tcp_port_factory: Any) -> None:  # noqa: ANN401
    docker, port = FakeDocker(), unused_tcp_port_factory()
    docker.down = True
    async with _listening(docker, port, set()):
        assert (await _ask(port, "GET /metrics HTTP/1.1\r\n\r\n")).startswith("HTTP/1.1 503")
        docker.down = False
        assert (await _ask(port, "GET /metrics HTTP/1.1\r\n\r\n")).startswith("HTTP/1.1 200")


@pytest.mark.parametrize("host", ["0.0.0.0", "::"])
async def test_every_interface_is_refused_as_the_address(host: str, unused_tcp_port_factory: Any) -> None:  # noqa: ANN401
    """The proxy's own port is closed by address, and a connection never arrives on "any"."""
    closed_to, port = set[str](), unused_tcp_port_factory()
    await asyncio.wait_for(serve_figures(ContainerFigures(FakeDocker().ask, "shop"), host, port, closed_to), 10)
    assert closed_to == set()
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)


async def test_the_proxy_serves_the_figures_beside_its_own_port_and_stops_with_them(
    monkeypatch: pytest.MonkeyPatch, unused_tcp_port_factory: Any, tmp_path: Any,  # noqa: ANN401
) -> None:
    import os
    import signal

    own, port = unused_tcp_port_factory(), unused_tcp_port_factory()
    monkeypatch.setattr(figures_module, "PORT", port)
    monkeypatch.setenv("DOCKER_PROXY_FIGURES", "true")
    monkeypatch.setenv("DOCKER_PROXY_FIGURES_HOST", "127.0.0.1")
    policy = DockerApiPolicy(frozenset(), frozenset())
    running = asyncio.ensure_future(serve("127.0.0.1", own, str(tmp_path / "none.sock"), {}, policy, instance="t"))
    async with asyncio.timeout(20):
        while True:
            try:
                answer = await _ask(port, "GET /metrics HTTP/1.1\r\n\r\n")
                break
            except OSError:
                await asyncio.sleep(0)
        assert answer.startswith("HTTP/1.1 503")  # there is no daemon behind it here
        os.kill(os.getpid(), signal.SIGTERM)
        await running
