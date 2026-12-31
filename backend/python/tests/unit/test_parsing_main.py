"""Unit tests for app.parsing_main — Parsing service FastAPI entrypoint."""

import json
import logging
from collections.abc import Iterator
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import httpx
import pytest

from tests.support.eventually import until
from tests.support.log_capture import failure_line

if TYPE_CHECKING:
    import threading


@pytest.fixture(autouse=True)
def _no_fleet_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests stand in for the services' collaborators; the fleet Redis binding is exercised, unpatched, in
    tests/unit/services/messaging/test_fleet_state_startup.py and the spend integration tests."""
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setattr("app.parsing_main.bind_service_fleet", AsyncMock(return_value=MagicMock(aclose=AsyncMock())))



class TestHealthCheck:
    async def test_governor_stats_failure_is_not_echoed(self, caplog: pytest.LogCaptureFixture) -> None:
        """Still healthy; the exception goes to the log and the payload says only that stats are unavailable."""
        from app.parsing_main import app as parsing_main_app
        from app.parsing_main import health_check

        error = RuntimeError("SENTINEL /sys/fs/cgroup/memory.max")
        mock_governor = MagicMock()
        mock_governor.admission_explain.return_value = {}
        mock_governor.stats.side_effect = error
        mock_governor.fleet_ceilings.heavy = 6
        mock_registry = MagicMock()
        mock_registry.list_all_formats.return_value = {"pdf": ["default"]}

        with (
            patch.object(parsing_main_app.state, "parser_registry", mock_registry, create=True),
            patch.object(parsing_main_app.state, "governor", mock_governor, create=True),
            patch("app.parsing_main.container") as mock_container,
            caplog.at_level(logging.WARNING),
        ):
            mock_container.logger.return_value = logging.getLogger("parsing_health_test")
            result = await health_check()

        assert result.status_code == 200
        body = json.loads(result.body)
        assert {key: body[key] for key in ("status", "service", "formats", "resource_governor")} == {
            "status": "healthy",
            "service": "parsing",
            "formats": ["pdf"],
            "resource_governor": {"error": "unavailable"},
        }
        assert set(body) == {
            "status", "service", "formats", "resource_governor", "llm_gateway", "llm_wire_hooks", "cpu", "lanes", "admission", "load", "paid_calls",
        }
        assert "SENTINEL" not in result.body.decode()
        failure_line(
            caplog.records, "parsing.health.governor_stats_unavailable", "internal", logging.WARNING,
            "SENTINEL", "/sys/fs/cgroup",
        )

    async def test_lane_stats_run_off_the_event_loop(self) -> None:
        """Both can wait up to a second on the lane mutex; neither may hold the loop
        nor queue behind parse work on the default executor."""
        import threading

        from app.parsing_main import app as parsing_main_app
        from app.parsing_main import health_check

        seen: dict[str, str] = {}
        mock_registry = MagicMock()
        mock_registry.list_all_formats.return_value = {}
        governor = MagicMock()
        governor.admission_explain.return_value = {}
        governor.stats.side_effect = lambda: seen.setdefault("stats", threading.current_thread().name) and {}

        def fake_lanes_health(*_args: object) -> dict[str, object]:
            seen["lanes"] = threading.current_thread().name
            return {}

        with (
            patch.object(parsing_main_app.state, "parser_registry", mock_registry, create=True),
            patch.object(parsing_main_app.state, "governor", governor, create=True),
            patch("app.parsing_main.lanes_health", side_effect=fake_lanes_health),
        ):
            await health_check()

        assert set(seen) == {"stats", "lanes"}
        assert all(name.startswith("health-stats") for name in seen.values())

    async def test_health_answers_while_parse_work_fills_the_default_executor(self) -> None:
        """Conversions and to_thread offloads can occupy every default-executor
        thread; the liveness probe must still answer."""
        import asyncio
        import threading
        from concurrent.futures import ThreadPoolExecutor

        from app.parsing_main import app as parsing_main_app
        from app.parsing_main import health_check

        mock_registry = MagicMock()
        mock_registry.list_all_formats.return_value = {}
        governor = MagicMock()
        governor.admission_explain.return_value = {}
        governor.stats.return_value = {}
        release = threading.Event()
        loop = asyncio.get_running_loop()
        busy = ThreadPoolExecutor(max_workers=1)
        loop.set_default_executor(busy)
        blocker = asyncio.to_thread(release.wait, 30)
        blocker_task = asyncio.ensure_future(blocker)
        try:
            with (
                patch.object(parsing_main_app.state, "parser_registry", mock_registry, create=True),
                patch.object(parsing_main_app.state, "governor", governor, create=True),
                patch("app.parsing_main.lanes_health", return_value={}),
            ):
                response = await asyncio.wait_for(health_check(), 5)
            assert response.status_code == 200
        finally:
            release.set()
            await blocker_task
            busy.shutdown(wait=True)

    async def test_health_reports_lanes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.parsing_main import app as parsing_main_app
        from app.parsing_main import health_check

        mock_registry = MagicMock()
        mock_registry.list_all_formats.return_value = {}
        governor = MagicMock()
        governor.admission_explain.return_value = {}
        governor.fleet_ceilings.heavy = 6
        governor.stats.return_value = {}
        # An explicit thread count in the environment would make the plan "explicit_threads".
        monkeypatch.delenv("PDF_TABLE_MODEL_THREADS", raising=False)
        with (
            patch.object(parsing_main_app.state, "parser_registry", mock_registry, create=True),
            patch.object(parsing_main_app.state, "governor", governor, create=True),
            patch("app.parsing_main.effective_cpu_count", return_value=8),
        ):
            body = json.loads((await health_check()).body)

        assert set(body["lanes"]) == {"mode", "plan", "in_use_domain"}
        assert body["lanes"]["mode"] == "off"
        assert body["lanes"]["in_use_domain"] is None
        assert body["lanes"]["plan"] == {
            "cpus": 8, "heavy": 6, "lanes": 3, "threads_per_lane": 2,
            "cpus_per_lane": 2, "source": "rule",
        }

    async def test_lanes_block_without_governor(self) -> None:
        from app.parsing_main import app as parsing_main_app
        from app.parsing_main import health_check

        mock_registry = MagicMock()
        mock_registry.list_all_formats.return_value = {}
        with (
            patch.object(parsing_main_app.state, "parser_registry", mock_registry, create=True),
            patch.object(parsing_main_app.state, "governor", None, create=True),
        ):
            body = json.loads((await health_check()).body)

        assert body["lanes"] == {"mode": "off", "plan": None, "in_use_domain": None}

    async def test_reports_cpu_source_and_pool_sizes(self) -> None:
        from app.parsing_main import app as parsing_main_app
        from app.parsing_main import health_check

        mock_registry = MagicMock()
        mock_registry.list_all_formats.return_value = {}
        with (
            patch.object(parsing_main_app.state, "parser_registry", mock_registry, create=True),
            patch.object(parsing_main_app.state, "governor", None, create=True),
            patch("app.parsing_main.effective_cpu_count", return_value=3),
            patch("app.parsing_main.effective_cpu_source", return_value="cgroup_v2"),
            patch("app.parsing_main.pdf_raster_pool_size", return_value=2),
        ):
            body = json.loads((await health_check()).body)

        assert body["cpu"] == {"effective_cpus": 3, "source": "cgroup_v2", "pdf_raster_workers": 2}

    async def test_reports_scaled_rasterizer_pool_size(self) -> None:
        from app.modules.parsers.pdf import pdf_rasterizer
        from app.parsing_main import app as parsing_main_app
        from app.parsing_main import health_check
        from app.utils import worker_scaling

        mock_registry = MagicMock()
        mock_registry.list_all_formats.return_value = {}
        with (
            patch.object(parsing_main_app.state, "parser_registry", mock_registry, create=True),
            patch.object(parsing_main_app.state, "governor", None, create=True),
            patch.object(pdf_rasterizer, "PDF_RASTER_WORKERS", 6),
            patch.dict(worker_scaling._state, {"workers": 3}),
        ):
            body = json.loads((await health_check()).body)

        assert body["cpu"]["pdf_raster_workers"] == 2


class TestLiveness:
    """``/health/live`` answers while the deep ``/health`` is stuck, and ``/health`` is bounded (parsing liveness)."""

    @pytest.fixture(autouse=True)
    def _clean_health_state(self) -> Iterator[None]:
        from app import parsing_main

        pending = getattr(parsing_main, "_PENDING_HEALTH_SECTIONS", {})
        pending.clear()
        yield
        pending.clear()

    @staticmethod
    def _client() -> httpx.AsyncClient:
        from app.parsing_main import app

        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://parsing")

    @staticmethod
    def _registry() -> MagicMock:
        registry = MagicMock()
        registry.list_all_formats.return_value = {}
        return registry

    @staticmethod
    def _stuck_governor(lock, calls: list[str], entered: "threading.Event | None" = None) -> MagicMock:
        """A governor whose admission read waits on ``lock`` (the real one takes its state lock there)."""
        governor = MagicMock()
        governor.fleet_ceilings.heavy = 6

        def admission_explain() -> dict:
            calls.append("admission_explain")
            if entered is not None:
                entered.set()  # the section is now running, about to wait on the lock
            if not lock.acquire(timeout=8):  # bounded, so a loop that waits here fails an assertion, not the suite
                return {}
            lock.release()
            return {"pools": "explained"}

        governor.admission_explain.side_effect = admission_explain
        governor.stats.return_value = {"heavy": 6}
        return governor

    async def test_live_answers_while_a_parse_and_the_health_stats_are_busy(self) -> None:
        """A parse holds the default executor, both health threads are taken, the state lock is held and a
        ``/health`` is in flight: ``/health/live`` still answers at once."""
        import asyncio
        import threading
        from concurrent.futures import ThreadPoolExecutor

        from app.parsing_main import app as parsing_main_app
        from app.services.resource_governor.controller import _HEALTH_EXECUTOR

        release = threading.Event()
        state_lock = threading.Lock()
        state_lock.acquire()
        loop = asyncio.get_running_loop()
        busy = ThreadPoolExecutor(max_workers=1)
        loop.set_default_executor(busy)
        parse = asyncio.ensure_future(asyncio.to_thread(release.wait, 30))
        health_threads = [_HEALTH_EXECUTOR.submit(release.wait, 30) for _ in range(2)]
        governor = self._stuck_governor(state_lock, [])
        try:
            with (
                patch.object(parsing_main_app.state, "parser_registry", self._registry(), create=True),
                patch.object(parsing_main_app.state, "governor", governor, create=True),
            ):
                async with self._client() as client:
                    deep = asyncio.ensure_future(client.get("/health"))
                    # Both health threads are taken, so no section can start: the deep call is in flight once its sections are queued.
                    from app import parsing_main

                    assert await until(lambda: "governor_admission" in parsing_main._PENDING_HEALTH_SECTIONS), "the deep call never queued its sections"
                    live = await asyncio.wait_for(client.get("/health/live"), 5)  # a hang guard, not a speed claim
                    assert live.status_code == 200
                    assert live.json() == {"status": "alive"}
                    # Ordered, not timed: the deep call is held by the state lock, so it cannot have finished before live did.
                    assert not deep.done(), "live answered only after the held deep call"
                    assert (await deep).status_code == 200
        finally:
            release.set()
            state_lock.release()
            for job in health_threads:
                job.result(timeout=10)
            await parse
            busy.shutdown(wait=True)

    def test_live_is_quick_while_deep_health_blocks(self) -> None:
        """The real app under uvicorn, its own thread: the governor's admission read waits on a held lock while
        several ``/health`` calls are in flight, and ``/health/live`` is timed from the moment it is SENT (from
        another thread), so a handler that blocks the event loop cannot hide the delay by also delaying the timer."""
        import socket
        import threading
        import time

        import uvicorn

        from app.parsing_main import app as parsing_main_app

        state_lock = threading.Lock()
        state_lock.acquire()
        calls: list[str] = []
        entered = threading.Event()
        governor = self._stuck_governor(state_lock, calls, entered)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(parsing_main_app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
        )
        runner = threading.Thread(target=server.run, daemon=True)
        base = f"http://127.0.0.1:{port}"
        deep: dict[int, tuple[float, int]] = {}

        def ask_deep(index: int) -> None:
            sent = time.monotonic()
            reply = httpx.get(f"{base}/health", timeout=30)
            deep[index] = (time.monotonic() - sent, reply.status_code)

        callers = [threading.Thread(target=ask_deep, args=(index,)) for index in range(8)]
        try:
            with (
                patch.object(parsing_main_app.state, "parser_registry", self._registry(), create=True),
                patch.object(parsing_main_app.state, "governor", governor, create=True),
                patch("app.parsing_main.lanes_health", return_value={"mode": "off"}),
                patch("app.parsing_main.container"),
                # Long enough that no host stall lets a deep call finish before the first live answer; the lock wait is 8 s.
                patch.dict("os.environ", {"PARSING_HEALTH_STATS_DEADLINE_SECONDS": "7"}),
            ):
                runner.start()
                for _ in range(200):
                    if server.started:
                        break
                    time.sleep(0.05)
                assert server.started, "the test server did not start"
                for caller in callers:
                    caller.start()
                assert entered.wait(30), "no deep call reached the held section"
                lives = []
                for _ in range(5):
                    reply = httpx.get(f"{base}/health/live", timeout=60)
                    # How many deep calls had finished when this live answer arrived (none, while the lock holds them).
                    lives.append((len(deep), reply.status_code, reply.json()))
                for caller in callers:
                    caller.join(30)
                assert [(code, body) for _, code, body in lives] == [(200, {"status": "alive"})] * 5
                # Ordered, not timed: a deep call that started the held section is still waiting (up to the 7 s deadline)
                # when the first live answer arrives, so the live route did not wait for it. The other deep calls see the
                # section pending and return at once, so only "not all finished" is stable.
                assert lives[0][0] < 8, lives
                assert len(deep) == 8 and {code for _, code in deep.values()} == {200}  # every deep call was answered (bounded) while the lock was held
                assert calls == ["admission_explain"], "a pending section was submitted again"
        finally:
            state_lock.release()
            server.should_exit = True
            if runner.is_alive():
                runner.join(10)

    def test_live_handler_touches_no_state(self) -> None:
        """The live route is a plain ``async def`` that awaits nothing and reads nothing but its own constant."""
        import ast
        import inspect
        import textwrap

        from app.parsing_main import app

        routes = [route for route in app.routes if getattr(route, "path", None) == "/health/live"]
        assert len(routes) == 1, "GET /health/live is not registered"
        (function,) = ast.parse(textwrap.dedent(inspect.getsource(routes[0].endpoint))).body
        assert isinstance(function, ast.AsyncFunctionDef)
        tree = ast.Module(body=[*function.body], type_ignores=[])  # the body only: the decorator names ``app``
        assert not [node for node in ast.walk(tree) if isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith))]
        called = {
            node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        assert called == {"JSONResponse"}
        names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        assert names == {"JSONResponse"}, names
        assert not [node for node in ast.walk(tree) if isinstance(node, ast.Attribute)]

    async def test_deep_health_has_one_deadline_and_never_blocks_live(self) -> None:
        """With the governor's lock held: ``/health`` answers inside 5 s, sections that finished keep their data,
        the stuck one says "unavailable", a second ``/health`` does not resubmit it, and ``/health/live`` is quick.
        Control: with the lock released the same call has everything."""
        import asyncio
        import threading

        from app import parsing_main
        from app.parsing_main import app as parsing_main_app

        state_lock = threading.Lock()
        state_lock.acquire()
        calls: list[str] = []
        entered = threading.Event()
        governor = self._stuck_governor(state_lock, calls, entered)
        waits: list[float | None] = []
        real_wait = asyncio.wait

        async def recording_wait(fs: object, **kwargs: object) -> object:
            waits.append(kwargs.get("timeout"))  # type: ignore[arg-type]
            return await real_wait(fs, **kwargs)  # type: ignore[arg-type]

        try:
            with (
                patch.object(parsing_main_app.state, "parser_registry", self._registry(), create=True),
                patch.object(parsing_main_app.state, "governor", governor, create=True),
                patch("app.parsing_main.lanes_health", return_value={"mode": "off"}),
                patch("app.parsing_main.container"),
                patch("app.parsing_main.asyncio.wait", recording_wait),
            ):
                async with self._client() as client:
                    first = asyncio.ensure_future(client.get("/health"))
                    assert await until(entered.is_set), "the deep call never reached the held section"
                    live = await client.get("/health/live")
                    still_waiting = not first.done()  # live answered while the deep call was still in its section wait
                    response = await first  # answered with the lock still held: the call is bounded by its section deadline
                    # The deadline is the code's own, not the host's: the one wait for the sections used the section deadline,
                    # and that deadline is below the startup probe's 5 s timeout.
                    assert waits == [parsing_main._health_deadline_seconds()] and waits[0] < 5.0, waits
                    assert state_lock.locked()
                    body = response.json()
                    assert response.status_code == 200
                    assert body["status"] == "healthy"
                    assert body["resource_governor"] == {"heavy": 6}
                    assert body["lanes"] == {"mode": "off"}
                    assert body["admission"] == {"error": "unavailable"}
                    assert live.status_code == 200
                    assert still_waiting, "live answered only after the deep call"

                    second = await client.get("/health")
                    assert state_lock.locked()  # answered while the section's earlier job is still held
                    assert second.json()["admission"] == {"error": "unavailable"}
                    assert calls == ["admission_explain"], "a pending section was submitted again"

                    state_lock.release()
                    assert await until(lambda: not parsing_main._PENDING_HEALTH_SECTIONS), "the held section never finished"
                    final = (await client.get("/health")).json()
                    assert final["admission"]["governor"] == {"pools": "explained"}
                    assert final["resource_governor"] == {"heavy": 6}
        finally:
            if state_lock.locked():
                state_lock.release()


class TestPdfParserWiring:
    """The default PDF parser sends long text PDFs to PdfPlumber unless PdfPlumber takes every PDF."""

    @staticmethod
    def _default_pdf_parser(monkeypatch, flag: str | None) -> tuple[object, type, type]:
        from unittest.mock import MagicMock

        from app.parsing_main import _build_registry
        from app.services.parsing.interface import ParserProvider
        from app.services.parsing.providers.docling_service_parser import (
            DoclingServiceParser,
        )
        from app.services.parsing.providers.pdfplumber_parser import PdfPlumberParser

        if flag is None:
            monkeypatch.delenv("ENABLE_PDFPLUMBER_PROCESSOR", raising=False)
        else:
            monkeypatch.setenv("ENABLE_PDFPLUMBER_PROCESSOR", flag)
        registry = _build_registry(MagicMock(), MagicMock())
        parser = registry.resolve("application/pdf", "pdf", ParserProvider.DEFAULT)
        return parser, DoclingServiceParser, PdfPlumberParser

    def test_docling_first_with_pdfplumber_for_long_pdfs(self, monkeypatch) -> None:
        parser, docling_cls, plumber_cls = self._default_pdf_parser(monkeypatch, None)

        assert isinstance(parser._primary, docling_cls)
        assert isinstance(parser._large, plumber_cls)

    def test_the_opt_in_flag_still_sends_every_pdf_to_pdfplumber(self, monkeypatch) -> None:
        parser, _, plumber_cls = self._default_pdf_parser(monkeypatch, "true")

        assert isinstance(parser._primary, plumber_cls)
        assert parser._large is None


class TestLifespan:
    async def test_shutdown_clears_parse_pool_governor_and_pool(self) -> None:
        """A governor left set makes the next parse in this process start a new pool."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from app.modules.parsers import parse_pool
        from app.modules.parsers.pdf import docling_processor, pdf_rasterizer
        from app.parsing_main import lifespan

        container = MagicMock()
        governor = MagicMock()
        governor.admission_explain.return_value = {}
        governor.run = AsyncMock()
        governor.ceilings = SimpleNamespace(heavy=1, light=1)
        app = MagicMock()
        pool = MagicMock()

        # The lifespan also hands the governor to these two; a later test expects them unset.
        saved = (
            parse_pool._State.governor,
            parse_pool._State.pool,
            docling_processor._resource_governor,
            pdf_rasterizer._resource_governor,
        )
        try:
            with (
                patch("app.parsing_main._get_initialized_container", new=AsyncMock(return_value=container)),
                patch("app.parsing_main._build_registry", return_value=MagicMock()),
                patch("app.parsing_main.is_local_cpu_embedding_configured", new=AsyncMock(return_value=False)),
                patch("app.parsing_main.ResourceGovernor", return_value=governor),
                patch("app.parsing_main.install_shutdown_gate"),  # a real gate would wrap pytest's own signal handlers
            ):
                async with lifespan(app):
                    assert parse_pool._State.governor is governor
                    parse_pool._State.pool = pool  # a pool started by a parse
            assert parse_pool._State.governor is None
            assert parse_pool._State.pool is None
            pool.shutdown.assert_called_once()
        finally:
            (
                parse_pool._State.governor,
                parse_pool._State.pool,
                docling_processor._resource_governor,
                pdf_rasterizer._resource_governor,
            ) = saved

    async def test_shutdown_order(self) -> None:
        """The pool stops before the governor closes the lane budget its workers lease from (T51)."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from app.modules.parsers import parse_pool
        from app.modules.parsers.pdf import docling_processor, pdf_rasterizer
        from app.parsing_main import lifespan

        order: list[str] = []
        governor = MagicMock()
        governor.admission_explain.return_value = {}
        governor.run = AsyncMock()
        governor.ceilings = SimpleNamespace(heavy=1, light=1)
        governor.stop.side_effect = lambda: order.append("governor.stop")
        governor.close.side_effect = lambda: order.append("governor.close")
        pool = MagicMock()
        pool.shutdown.side_effect = lambda: order.append("pool.shutdown")
        saved = (
            parse_pool._State.governor,
            parse_pool._State.pool,
            docling_processor._resource_governor,
            pdf_rasterizer._resource_governor,
        )
        try:
            with (
                patch("app.parsing_main._get_initialized_container", new=AsyncMock(return_value=MagicMock())),
                patch("app.parsing_main._build_registry", return_value=MagicMock()),
                patch("app.parsing_main.is_local_cpu_embedding_configured", new=AsyncMock(return_value=False)),
                patch("app.parsing_main.ResourceGovernor", return_value=governor),
                patch("app.parsing_main.install_shutdown_gate"),  # a real gate would wrap pytest's own signal handlers
            ):
                async with lifespan(MagicMock()):
                    parse_pool._State.pool = pool
            assert order.index("pool.shutdown") < order.index("governor.close")
            assert order.index("pool.shutdown") < order.index("governor.stop")
        finally:
            (
                parse_pool._State.governor,
                parse_pool._State.pool,
                docling_processor._resource_governor,
                pdf_rasterizer._resource_governor,
            ) = saved

    def test_shutdown_order_in_indexing_main(self) -> None:
        """Same rule in the indexing service, read from its source (its lifespan needs the whole app)."""
        import ast
        from pathlib import Path

        tree = ast.parse((Path(__file__).parents[2] / "app" / "indexing_main.py").read_text())
        lifespan = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_stop_service")
        lines = {
            ast.unparse(n.func): n.lineno
            for n in ast.walk(lifespan)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        }
        assert lines["parse_pool.shutdown_parse_pool"] < lines["governor.stop"] < lines["governor.close"]


class TestReadiness:
    """/health/ready asks the Docling service the pod calls; /health stays a liveness signal that does not."""

    async def test_ready_when_docling_answers(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import httpx

        from app.parsing_main import readiness

        with patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=SimpleNamespace(status_code=200))):
            result = await readiness()
        assert result.status_code == 200

    @pytest.mark.parametrize("failure", ["ConnectError", "ReadTimeout"])
    async def test_not_ready_when_docling_does_not_answer(self, failure: str) -> None:
        from unittest.mock import AsyncMock

        import httpx

        from app.parsing_main import readiness

        with patch.object(httpx.AsyncClient, "get", AsyncMock(side_effect=getattr(httpx, failure)("down"))):
            result = await readiness()
        assert result.status_code == 503
        assert json.loads(result.body)["docling"] == "unavailable"

    async def test_not_ready_when_docling_is_unhealthy(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import httpx

        from app.parsing_main import readiness

        with patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=SimpleNamespace(status_code=503))):
            result = await readiness()
        assert result.status_code == 503
