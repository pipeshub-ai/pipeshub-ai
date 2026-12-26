"""SIGTERM on the parsing service lets an in-flight request finish before the process exits.

The pod runs ``python -m app.parsing_main``, which calls ``uvicorn.run("app.parsing_main:app")``. uvicorn
installs its own SIGTERM handler while it serves, then imports the app string, so any handler the module
sets at import replaces it and drops the requests in flight. Two pins: the module sets none, and a service
started that way (module run as ``__main__``, app given as an import string) drains.
"""
import ast
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

PARSING_MAIN = Path(__file__).resolve().parents[2] / "app" / "parsing_main.py"

SERVICE = textwrap.dedent(
    """
    import asyncio, pathlib, sys
    import uvicorn
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/slow")
    async def slow():
        # Server-side marker that the request is in the handler; it stays pending until the test releases it.
        pathlib.Path(sys.argv[2]).write_text("started")
        while not pathlib.Path(sys.argv[3]).exists():
            await asyncio.sleep(0.05)
        return {"done": True}

    @app.get("/up")
    async def up():
        return {}

    if __name__ == "__main__":
        # As app/parsing_main.py does: an import string, so the module is imported again inside uvicorn.
        uvicorn.run("drain_service:app", host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
    """
)


def _child_env(**pinned: str) -> dict[str, str]:
    """The test process's environment minus its PARSING_DRAIN_* settings, so a value set on the machine cannot stretch
    the stop past the test's timeouts; the test pins what it needs."""
    return {**{k: v for k, v in os.environ.items() if not k.startswith("PARSING_DRAIN_")}, **pinned}


def test_the_module_installs_no_signal_handler_of_its_own() -> None:
    tree = ast.parse(PARSING_MAIN.read_text())
    top_level_calls = [
        ast.unparse(node.value.func) for node in tree.body if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
    ]
    assert "signal.signal" not in top_level_calls
    assert not any(isinstance(node, ast.FunctionDef) and node.name == "handle_sigterm" for node in tree.body)


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_a_service_started_the_way_the_pod_starts_it_drains_on_sigterm(tmp_path: Path) -> None:
    port = _free_port()
    started, release = tmp_path / "started", tmp_path / "release"
    (tmp_path / "drain_service.py").write_text(SERVICE)
    proc = subprocess.Popen(
        [sys.executable, "-m", "drain_service", str(port), str(started), str(release)], cwd=tmp_path,
        env=_child_env(PYTHONPATH=str(tmp_path)), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/up", timeout=2).read()
                break
            except OSError:
                assert proc.poll() is None and time.monotonic() < deadline, "the service did not start"
                time.sleep(0.3)
        result: dict[str, object] = {}

        def call() -> None:
            try:
                result["body"] = urllib.request.urlopen(f"http://127.0.0.1:{port}/slow", timeout=20).read()
            except Exception as exc:
                result["error"] = exc

        thread = threading.Thread(target=call)
        thread.start()
        deadline = time.monotonic() + 30
        while not started.exists():  # the request is inside the handler, not merely sent
            assert time.monotonic() < deadline and thread.is_alive(), result
            time.sleep(0.02)
        proc.send_signal(signal.SIGTERM)
        time.sleep(0.3)  # the signal is handled while the request is still pending
        release.touch()
        thread.join(timeout=20)
        assert "error" not in result, result
        assert b"done" in result["body"]
        # uvicorn re-raises the signal once it has drained, so the exit is a clean 0 or death by SIGTERM.
        assert proc.wait(timeout=20) in (0, -signal.SIGTERM)
    finally:
        if proc.poll() is None:
            proc.kill()


BACKEND = Path(__file__).resolve().parents[2]

MARKED_SERVICE = textwrap.dedent(
    """
    import asyncio, pathlib, signal, sys
    from contextlib import asynccontextmanager
    import uvicorn
    from fastapi import FastAPI

    from app.services.parsing.drain import set_drain_notice, until_drain_deadline
    from app.services.parsing.shutdown_gate import install_shutdown_gate

    @asynccontextmanager
    async def lifespan(_app):
        before = signal.getsignal(signal.SIGTERM)
        install_shutdown_gate(on_stop=set_drain_notice)
        after = signal.getsignal(signal.SIGTERM)
        pathlib.Path(sys.argv[4]).write_text(
            "wrapped" if after is not before and getattr(after, "_parsing_shutdown_gate_wrapped", False) else "not wrapped"
        )
        yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/slow")
    async def slow():
        async def parse():
            pathlib.Path(sys.argv[2]).write_text("started")
            await asyncio.sleep(120)
        return await until_drain_deadline(parse())

    @app.get("/up")
    async def up():
        return {}

    if __name__ == "__main__":
        uvicorn.run("marked_service:app", host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
    """
)


def test_a_parse_still_running_at_the_drain_deadline_is_answered_marked(tmp_path: Path) -> None:
    """Real uvicorn 0.54: the notice wraps its SIGTERM handler, a request in the handler gets the marked 503 at the
    deadline, a connection opened after the signal never gets an unmarked 5xx, and uvicorn still owns the exit."""
    port = _free_port()
    started, handlers = tmp_path / "started", tmp_path / "handlers"
    (tmp_path / "marked_service.py").write_text(MARKED_SERVICE)
    proc = subprocess.Popen(
        [sys.executable, "-m", "marked_service", str(port), str(started), "unused", str(handlers)], cwd=tmp_path,
        env=_child_env(PYTHONPATH=f"{tmp_path}{os.pathsep}{BACKEND}", PARSING_DRAIN_ANSWER_SECONDS="1"),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 90
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/up", timeout=2).read()
                break
            except OSError:
                assert proc.poll() is None and time.monotonic() < deadline, "the service did not start"
                time.sleep(0.3)
        assert handlers.read_text() == "wrapped"
        result: dict[str, object] = {}

        def call() -> None:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/slow", timeout=30).read()
                result["status"] = 200
            except urllib.error.HTTPError as exc:
                result["status"], result["mark"] = exc.code, exc.headers.get("X-Parsing-Draining")
            except Exception as exc:
                result["error"] = exc

        thread = threading.Thread(target=call)
        thread.start()
        deadline = time.monotonic() + 30
        while not started.exists():
            assert time.monotonic() < deadline and thread.is_alive(), result
            time.sleep(0.02)
        proc.send_signal(signal.SIGTERM)
        thread.join(timeout=30)
        assert result.get("status") == 503 and result.get("mark") == "1", result
        # A new connection after the signal: refused (the listener is closed), closed unanswered, or marked; never an
        # answer of any other kind, and never left hanging.
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/slow", timeout=3).read()
        except urllib.error.HTTPError as exc:
            assert exc.code == 503 and exc.headers.get("X-Parsing-Draining") == "1"
        except (urllib.error.URLError, ConnectionError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            assert isinstance(reason, (ConnectionRefusedError, ConnectionResetError)), repr(exc)
        else:
            pytest.fail("a request sent after the stop signal was answered as if the service were not stopping")
        assert proc.wait(timeout=30) in (0, -signal.SIGTERM)
    finally:
        if proc.poll() is None:
            proc.kill()
