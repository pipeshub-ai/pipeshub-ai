"""Start a service's uvicorn server with one or more worker processes (the query service and the Knowledge Hub read service)."""

from __future__ import annotations

import logging
import os
import sys
import warnings

import uvicorn

from app.utils.env_utils import uvicorn_worker_healthcheck_timeout

logger = logging.getLogger(__name__)


def worker_count(*names: str) -> int:
    """The first of ``names`` that is set, as a worker count of at least 1; 1 when none is set.

    A bad value must not raise: a service reads this at the top of its ``lifespan`` too, so a ``ValueError`` there would crash it before it
    serves and leave process_monitor.sh restart-looping it behind an opaque traceback.
    """
    for var in names:
        raw = (os.getenv(var) or "").strip()
        if not raw:
            continue
        try:
            return max(1, int(raw))
        except ValueError:
            logger.warning("%s=%r is not an integer; falling back to a single worker", var, raw)
            return 1
    return 1


def run_uvicorn(app_path: str, *, workers_env: str, exec_sentinel: str, host: str, port: int, workers: int, reload: bool) -> None:
    """Serve ``app_path`` (``module:attribute``) with ``workers`` processes, and publish the count used in ``workers_env``."""
    if reload and workers > 1:
        warnings.warn(
            f"{workers_env}>1 is not compatible with reload=True; falling back to 1 worker.",
            RuntimeWarning,
            stacklevel=3,
        )
        workers = 1
    # Each worker re-imports the app module in its own process and sizes its budgets from the env var, so publish the count actually
    # used: otherwise run(workers=N), or the reload downgrade above, leaves the children scaling for a different number.
    os.environ[workers_env] = str(workers)
    if workers > 1 and getattr(sys, "frozen", False):
        # A PyInstaller build cannot do either half of this: sys.executable is the app binary and its bootloader ignores "-m uvicorn",
        # and falling through to uvicorn.run(workers=N) needs multiprocessing.freeze_support(). Refuse rather than crash-loop.
        # A PyInstaller (sys.frozen) native build produces this; no current build does, but the guard stays for one that does.
        logger.warning(
            "%s=%s ignored: multiple workers are unsupported in a frozen build; serving with one worker", workers_env, workers,
        )
        workers = 1
        os.environ[workers_env] = "1"
    if workers > 1 and not os.getenv(exec_sentinel):
        # uvicorn spawns workers, and a spawned child re-imports the parent's __main__. Reached via `python -m <app module>`, __main__ IS
        # that module, so every child imports the whole app twice (once as __mp_main__, once for the app string) and dies silently
        # before serving, leaving the supervisor respawning forever. Hand off to the uvicorn CLI so __main__ is uvicorn's own module.
        # execvp keeps the PID, so process_monitor.sh's restart-on-death loop still tracks us. The sentinel makes a second exec
        # impossible: in a frozen build sys.executable is the app binary itself, which would otherwise re-enter here forever.
        os.environ[exec_sentinel] = "1"
        argv = [
            sys.executable, "-m", "uvicorn", app_path,
            "--host", host, "--port", str(port),
            "--log-level", "info", "--no-access-log", "--workers", str(workers),
            "--timeout-worker-healthcheck", str(uvicorn_worker_healthcheck_timeout()),
        ]
        try:
            os.execvp(sys.executable, argv)
            return  # execvp never returns; this only keeps mocked tests honest
        except OSError:
            # Falling through serves on a single worker, which beats not serving.
            logger.exception("Could not exec the uvicorn CLI (%s); continuing with one worker", argv)
            os.environ.pop(exec_sentinel, None)
            workers = 1
            os.environ[workers_env] = "1"
    uvicorn.run(
        app_path,
        host=host,
        port=port,
        log_level="info",
        access_log=False,
        reload=reload,
        workers=workers,
        timeout_worker_healthcheck=uvicorn_worker_healthcheck_timeout(),
    )
