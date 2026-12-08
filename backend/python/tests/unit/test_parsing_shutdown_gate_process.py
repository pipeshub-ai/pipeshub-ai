"""A real service process loses no request across SIGTERM while the router still sends it work.

The service is started the way the parsing pod starts the parsing service (``python -m``, the app as an import
string, so uvicorn installs its handlers and the lifespan wraps them with ``install_shutdown_gate``). A client sends
requests without pause on a new connection each. SIGTERM arrives mid-stream; the router is modelled as removing the
endpoint ``ROUTE_AWAY_SECONDS`` later, after which the client stops. Until then not one request may fail, readiness
must read 503 from the signal on, a request in flight at the signal must finish, and the process must exit by its own orderly stop.

The control run has no delay (the behaviour before the fix): uvicorn stops accepting at once and the same client sees failures.
"""
import os
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

DELAY_SECONDS = 3.0
ROUTE_AWAY_SECONDS = 1.5  # the endpoint is gone from the router this long after the signal; less than the delay
SLOW_SECONDS = 2.0

SERVICE = textwrap.dedent(
    """
    import asyncio, os, pathlib, sys
    from contextlib import asynccontextmanager

    import uvicorn
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    from app.services.parsing.drain import set_drain_notice, until_drain_deadline
    from app.services.parsing.shutdown_gate import get_shutdown_gate, inflight_drain_seconds, install_shutdown_gate


    @asynccontextmanager
    async def lifespan(app):
        install_shutdown_gate(on_stop=set_drain_notice)
        yield


    app = FastAPI(lifespan=lifespan)


    @app.get("/work")
    async def work():
        async def parse():
            return JSONResponse(content={"ok": True})
        return await until_drain_deadline(parse())


    def entered(name):
        # The request is inside its handler: the test waits for this file, not for a fixed time.
        pathlib.Path(os.environ["MARKER_DIR"], name).write_text("in")


    @app.get("/hold")
    async def hold():
        async def parse():
            entered("hold")
            await asyncio.sleep(120)
            return JSONResponse(content={"ok": True})
        return await until_drain_deadline(parse())


    @app.get("/slow")
    async def slow():
        entered("slow")
        await asyncio.sleep(float(sys.argv[2]))
        return {"done": True}


    @app.get("/health/ready")
    async def ready():
        draining = get_shutdown_gate().draining
        return JSONResponse(status_code=503 if draining else 200, content={"draining": draining})


    if __name__ == "__main__":
        uvicorn.run("drain_handoff_service:app", host="127.0.0.1", port=int(sys.argv[1]), log_level="warning",
                    timeout_graceful_shutdown=int(inflight_drain_seconds()) if inflight_drain_seconds() else None)
    """
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _get(port: int, path: str, timeout: float = 10, headers: bool = False):  # noqa: ANN202
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
            return (response.status, response.read(), dict(response.headers)) if headers else (response.status, response.read())
    except urllib.error.HTTPError as error:
        return (error.code, error.read(), dict(error.headers)) if headers else (error.code, error.read())


def _wait_for(condition, what: str, timeout: float = 30) -> None:
    """Wait until *condition()* holds; the poll only paces the check, it is not the thing waited on."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


def _start(tmp_path: Path, extra_env: dict[str, str]) -> tuple[subprocess.Popen, int]:
    port = _free_port()
    (tmp_path / "drain_handoff_service.py").write_text(SERVICE)
    (tmp_path / "markers").mkdir(exist_ok=True)
    backend_python = str(Path(__file__).resolve().parents[2])
    # PARSING_DRAIN_* set on the machine would change the stop the test times; only extra_env sets them.
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("PARSING_DRAIN_")},
        "PYTHONPATH": os.pathsep.join([str(tmp_path), backend_python]),
        "MARKER_DIR": str(tmp_path / "markers"), **extra_env,
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "drain_handoff_service", str(port), str(SLOW_SECONDS)],
        cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                assert _get(port, "/health/ready", timeout=2)[0] == 200
                return proc, port
            except OSError:
                assert proc.poll() is None and time.monotonic() < deadline, "the service did not start"
                time.sleep(0.1)
    except BaseException:
        # The caller owns the child only once it is ready; on a failed start nobody else would reap it.
        proc.kill()
        proc.wait()
        raise


def _run_signal_during_traffic(tmp_path: Path, delay: float) -> dict:
    proc, port = _start(tmp_path, {"PARSING_DRAIN_DELAY_SECONDS": str(delay)})
    result: dict = {"failures": [], "ok": 0, "ready_after_signal": [], "slow": None}
    stop_client = threading.Event()
    client_thread: threading.Thread | None = None
    try:
        assert _get(port, "/health/ready")[0] == 200

        slow: dict = {}
        slow_thread = threading.Thread(target=lambda: slow.update(zip(("status", "body"), _get(port, "/slow", 30))))
        slow_thread.start()
        _wait_for((tmp_path / "markers" / "slow").exists, "the slow request to enter its handler")

        def client() -> None:
            while not stop_client.is_set():
                try:
                    status, _ = _get(port, "/work", timeout=5)
                    if status == 200:
                        result["ok"] += 1
                    else:
                        result["failures"].append(status)
                except OSError as error:
                    result["failures"].append(type(error).__name__)
                time.sleep(0.01)

        client_thread = threading.Thread(target=client, daemon=True)
        client_thread.start()
        _wait_for(lambda: result["ok"] >= 10, "traffic to be flowing")

        proc.send_signal(signal.SIGTERM)
        signalled = time.monotonic()
        while time.monotonic() - signalled < ROUTE_AWAY_SECONDS:
            try:
                result["ready_after_signal"].append(_get(port, "/health/ready", timeout=2)[0])
            except OSError as error:
                result["ready_after_signal"].append(type(error).__name__)
            time.sleep(0.1)
        stop_client.set()  # the router no longer sends work here
        client_thread.join()
        slow_thread.join(timeout=30)
        result["slow"] = slow
        result["exit_code"] = proc.wait(timeout=30)
        result["exited_after"] = time.monotonic() - signalled
        return result
    finally:
        stop_client.set()  # a failed wait must not leave the traffic thread retrying
        if client_thread is not None:
            client_thread.join(timeout=30)
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_no_request_fails_between_sigterm_and_the_endpoint_leaving_the_router(tmp_path: Path) -> None:
    result = _run_signal_during_traffic(tmp_path, DELAY_SECONDS)

    assert result["failures"] == []
    assert result["ok"] > 20, "the client must have sent traffic across the window"
    assert result["ready_after_signal"], "readiness was never read after the signal"
    assert set(result["ready_after_signal"]) == {503}, result["ready_after_signal"]
    assert result["slow"] == {"status": 200, "body": b'{"done":true}'}
    # uvicorn re-raises the signal it caught once it has shut down cleanly, so a clean stop reads as 0 or -SIGTERM.
    assert result["exit_code"] in (0, -signal.SIGTERM)
    assert result["exited_after"] >= DELAY_SECONDS, "the stop began before the delay ran out"


def test_control_without_the_delay_requests_fail(tmp_path: Path) -> None:
    result = _run_signal_during_traffic(tmp_path, 0)

    assert result["failures"], "with no delay the same client must see refused connections"


def test_the_stop_runs_in_one_order_ready_flips_then_serving_then_notice_then_the_bound(tmp_path: Path) -> None:
    """delay 3 s, answer window 2 s, in-flight bound 6 s. From the signal: readiness 503 at once; parses are served (not
    marked 503) until the delay ends; a parse still running then is answered with the marked 503 one answer window
    after the notice; the process is gone by delay + bound."""
    delay, answer, bound = 3.0, 2.0, 6.0
    proc, port = _start(tmp_path, {
        "PARSING_DRAIN_DELAY_SECONDS": str(delay),
        "PARSING_DRAIN_ANSWER_SECONDS": str(answer),
        "PARSING_DRAIN_INFLIGHT_SECONDS": str(bound),
    })
    try:
        held: dict = {}

        def hold() -> None:
            held["status"], _, held["headers"] = _get(port, "/hold", timeout=30, headers=True)
            held["answered_at"] = time.monotonic()

        holder = threading.Thread(target=hold)
        holder.start()
        _wait_for((tmp_path / "markers" / "hold").exists, "the held parse to enter its handler")
        proc.send_signal(signal.SIGTERM)
        signalled = time.monotonic()
        during_delay = []
        while time.monotonic() - signalled < delay - 0.7:
            during_delay.append(_get(port, "/work", timeout=5)[0])
            time.sleep(0.05)
        holder.join(timeout=30)
        exit_code = proc.wait(timeout=30)
        exited_at = time.monotonic()
        stopped_after = exited_at - signalled

        assert len(during_delay) >= 9
        assert during_delay == [200] * len(during_delay), "a parse during the delay was refused"
        assert held["status"] == 503 and held["headers"].get("x-parsing-draining") == "1"
        # the answer comes one window after the notice, which is set when the delay ends
        answered_after_signal = held["answered_at"] - signalled
        # the answer is not early (a floor, which a busy host cannot break) and it goes out before the process exits (an order)
        assert answered_after_signal >= delay + answer - 0.3, answered_after_signal
        assert held["answered_at"] <= exited_at
        assert exit_code in (0, -signal.SIGTERM)
        assert stopped_after >= delay  # the stop did not begin before the delay ran out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
