"""process_monitor.sh turns the model hub clients offline for every Python service in a Private AI mode, and only then."""

import contextlib
import os
import pathlib
import signal
import subprocess

import pytest

from tests.support.settle import SETTLE_S
from tests.unit.deployment.test_process_monitor_stop import _wait_for

SCRIPT = pathlib.Path(__file__).resolve().parents[5] / "deployment" / "process_monitor.sh"
OFFLINE = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
           "OPENVINO_TELEMETRY_OPTOUT": "1"}


def _service_env(tmp_path: pathlib.Path, env: dict[str, str]) -> dict[str, str]:
    """Run the real script against stub python/node/curl; return the environment the embedding server got."""
    app = tmp_path / "app"
    (app / "python").mkdir(parents=True)
    (app / "backend").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    seen = tmp_path / "embedding.env"
    python = bin_dir / "python"
    python.write_text(
        # written whole, then renamed: the test kills the session as soon as the file appears
        f'#!/bin/bash\ncase "$*" in *app.capacity*) exit 0 ;; *app.embedding_main*) env > {seen}.part && mv {seen}.part {seen} ;; esac\n'
        "exec sleep 60\n"
    )
    python.chmod(0o755)
    (bin_dir / "node").write_text("#!/bin/bash\nexec sleep 60\n")
    (bin_dir / "node").chmod(0o755)
    (bin_dir / "curl").write_text("#!/bin/bash\nexit 0\n")
    (bin_dir / "curl").chmod(0o755)
    script = tmp_path / "process_monitor.sh"
    script.write_text(SCRIPT.read_text().replace("/app/", f"{app}/"))
    # Its own session, killed whole: the test reads the embedding server's start, not the monitor's stop. A SIGTERM
    # here lands while the script is still starting services, and its stop waits for every child: one started but not
    # yet recorded by PID is never signalled, and its stub sleeps 60 s.
    with (tmp_path / "monitor.out").open("w") as sink:
        proc = subprocess.Popen(
            ["bash", str(script)],
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "CHECK_INTERVAL": "1", "STARTUP_POLL_SECONDS": "1",
                 "AGENT_HARNESS_WORKER_ENABLED": "false", **env},
            stdout=sink, stderr=subprocess.STDOUT, start_new_session=True,
        )
    try:
        _wait_for(lambda: seen.exists() or proc.poll() is not None, SETTLE_S)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    assert seen.exists(), "the embedding server was not started:\n" + (tmp_path / "monitor.out").read_text()
    return dict(line.split("=", 1) for line in seen.read_text().splitlines() if "=" in line)


@pytest.mark.parametrize("mode", ["cpu", "gpu_small", " gpu_large ", "clo ud"])
def test_a_private_mode_starts_every_service_offline(tmp_path: pathlib.Path, mode: str) -> None:
    env = _service_env(tmp_path, {"PIPESHUB_AI_MODE": mode})
    assert {k: env.get(k) for k in OFFLINE} == OFFLINE


@pytest.mark.parametrize("mode", [None, "", "cloud", " \tcloud\n"])
def test_cloud_mode_leaves_the_hub_settings_as_they_were(tmp_path: pathlib.Path, mode: str | None) -> None:
    env = _service_env(tmp_path, {} if mode is None else {"PIPESHUB_AI_MODE": mode, "HF_HUB_OFFLINE": ""})
    assert all(env.get(k, "") == "" for k in OFFLINE)
