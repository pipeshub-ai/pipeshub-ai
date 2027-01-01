"""The memory and restarts of this stack's containers, for a monitoring collector to scrape (off unless ``DOCKER_PROXY_FIGURES`` is
set).

Container metrics need the Docker API, and whoever may ask it can read every container's environment, secrets included. So the
proxy asks, and serves the figures alone, as Prometheus text on ``GET /metrics``: for each running container of one Compose
project its memory, its memory limit and how often Docker restarted it, with its service, name, id, image and host name. Nothing else of the
daemon can be reached through this listener, and nothing can be changed.

It listens on one address, the proxy's on the network it shares with the collector, and the proxy's own port is closed there
(``docker_proxy.serve``): that network gives the figures and no more. The daemon is asked in its own API version, and at most once
in ``KEPT_S`` however often the listener is asked. Whatever fails here is logged and leaves the proxy as it is.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger("docker_proxy.figures")

PORT = 2376
KEPT_S = 20.0
CALL_S = 8.0
AT_ONCE = 8
MAX_CONTAINERS = 200
MAX_REQUEST_BYTES = 8192
BIND_AGAIN_S = 30.0
PROJECT_LABEL, SERVICE_LABEL = "com.docker.compose.project", "com.docker.compose.service"
_SERIES = (
    ("container_memory_usage_total_bytes", "gauge", "Memory in use, without the page cache that can be dropped"),
    ("container_memory_usage_limit_bytes", "gauge", "Memory limit; the host's memory for a container without one"),
    ("container_restarts_total", "counter", "Times Docker restarted the container"),
)

AskDaemon = "Callable[[str], Awaitable[tuple[int, Any]]]"


def memory_in_use(stats: dict[str, Any]) -> int:
    """What ``docker stats`` shows: the usage less the inactive page cache (cgroup v2's name for it, then v1's)."""
    memory = stats.get("memory_stats") or {}
    used, detail = memory.get("usage"), memory.get("stats") or {}
    if not isinstance(used, int):
        return 0  # no process: it waits for its next try
    cache = detail.get("inactive_file", detail.get("total_inactive_file", 0))
    return used - cache if isinstance(cache, int) and cache < used else used


def _label(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


Row = tuple[dict[str, object], tuple[int, int, int]]


def as_text(rows: list[Row]) -> str:
    lines: list[str] = []
    for at, (name, kind, explained) in enumerate(_SERIES):
        lines += [f"# HELP {name} {explained}", f"# TYPE {name} {kind}"]
        for labels, figures in rows:
            named = ",".join(f'{key}="{_label(value)}"' for key, value in labels.items())
            lines.append(f"{name}{{{named}}} {figures[at]}")
    return "\n".join(lines) + "\n"


class ContainerFigures:
    def __init__(self, ask: AskDaemon, project: str, clock: Callable[[], float] = time.monotonic) -> None:  # type: ignore[valid-type]
        self._ask, self._project, self._clock = ask, project, clock
        self._lock = asyncio.Lock()
        self._kept: tuple[float, str] | None = None

    async def text(self) -> str:
        """Raises when the containers cannot be listed; one that cannot be read is left out."""
        async with self._lock:
            if self._kept is None or self._clock() - self._kept[0] >= KEPT_S:
                self._kept = (self._clock(), as_text(await self._read()))
            return self._kept[1]

    async def _get(self, path: str) -> Any:  # noqa: ANN401
        status, answer = await asyncio.wait_for(self._ask(path), CALL_S)
        if status != 200:
            raise RuntimeError(f"the daemon answered {status}")
        return answer

    async def _read(self) -> list[Row]:
        """The containers docker_stats reports: those Docker calls running and that are not paused. One in a crash loop is among
        them while it waits for its next try: without it its restarts would stop counting, and it would read as one that is gone.
        It uses no memory then and its limit is not known, so both are 0."""
        filters = json.dumps({"label": [f"{PROJECT_LABEL}={self._project}"], "status": ["running", "restarting"]})
        listed = await self._get(f"/containers/json?filters={quote(filters, safe='')}")
        gate = asyncio.Semaphore(AT_ONCE)

        async def one(item: dict[str, Any]) -> Row | None:
            path = f"/containers/{quote(str(item['Id']), safe='')}"
            async with gate:
                stats = await self._get(f"{path}/stats?stream=false&one-shot=true")
                info = await self._get(f"{path}/json")
            state = info.get("State") or {}
            if not state.get("Running") or state.get("Paused"):
                return None  # it ended, or was paused, after the list was made
            limit = (stats.get("memory_stats") or {}).get("limit") or 0
            name = str(info.get("Name") or "").lstrip("/")
            config = info.get("Config") or {}
            labels = {
                "compose_project": self._project, "compose_service": (item.get("Labels") or {}).get(SERVICE_LABEL) or name, "container_name": name,
                "container_id": item["Id"], "container_image_name": config.get("Image") or "", "container_hostname": config.get("Hostname") or "",
            }
            return labels, (memory_in_use(stats), limit, info.get("RestartCount") or 0)

        found = await asyncio.gather(*(one(item) for item in listed[:MAX_CONTAINERS]), return_exceptions=True)
        return sorted((row for row in found if row is not None and not isinstance(row, BaseException)), key=lambda row: str(row[0]["container_name"]))


async def _answer(figures: ContainerFigures, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    status, kind, body = "404 Not Found", "text/plain", ""
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), CALL_S)
        if head.split(b" ")[:2] == [b"GET", b"/metrics"]:
            try:
                status, kind, body = "200 OK", "text/plain; version=0.0.4; charset=utf-8", await figures.text()
            except Exception as exc:  # the class only: the scrape fails and the next one asks again
                logger.warning("the containers could not be read (%s)", type(exc).__name__)
                status = "503 Service Unavailable"
        sent = body.encode()
        writer.write(f"HTTP/1.1 {status}\r\nContent-Type: {kind}\r\nContent-Length: {len(sent)}\r\nConnection: close\r\n\r\n".encode() + sent)
        await asyncio.wait_for(writer.drain(), CALL_S)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, asyncio.TimeoutError):
        pass  # the client left, or sent no request
    finally:
        writer.close()


async def serve_figures(figures: ContainerFigures, host: str, port: int, closed_to: set[str]) -> None:
    """Listen on ``host`` alone until cancelled, and add its addresses to ``closed_to``. A name that is not there yet is
    asked for again: the proxy does not wait for this listener."""
    while True:
        try:
            found = await asyncio.get_running_loop().getaddrinfo(host, port)
            addresses = {str(entry[4][0]) for entry in found}
            if any(ipaddress.ip_address(address).is_unspecified for address in addresses):
                # Every interface: the proxy could not tell which of its own addresses to close.
                logger.error("container figures are off: DOCKER_PROXY_FIGURES_HOST must name one address of this container")
                return
            closed_to |= addresses
            server = await asyncio.start_server(
                lambda r, w: _answer(figures, r, w), sorted(addresses), port, limit=MAX_REQUEST_BYTES)
        except OSError as exc:
            logger.warning("container figures cannot listen on %s:%d (%s); trying again", host, port, type(exc).__name__)
            await asyncio.sleep(BIND_AGAIN_S)
            continue
        logger.info("container figures on %s:%d", host, port)
        async with server:
            await server.serve_forever()
