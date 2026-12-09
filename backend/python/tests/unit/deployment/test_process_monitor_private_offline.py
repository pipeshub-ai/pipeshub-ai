"""process_monitor.sh turns the model hub clients offline for every Python service in a Private AI mode, and only then."""

import pathlib
import subprocess
import time

import pytest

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
        f'#!/bin/bash\ncase "$*" in *app.capacity*) exit 0 ;; *app.embedding_main*) env > {seen} ;; esac\n'
        "exec sleep 60\n"
    )
    python.chmod(0o755)
    (bin_dir / "node").write_text("#!/bin/bash\nexec sleep 60\n")
    (bin_dir / "node").chmod(0o755)
    (bin_dir / "curl").write_text("#!/bin/bash\nexit 0\n")
    (bin_dir / "curl").chmod(0o755)
    script = tmp_path / "process_monitor.sh"
    script.write_text(SCRIPT.read_text().replace("/app/", f"{app}/"))
    proc = subprocess.Popen(
        ["bash", str(script)],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "CHECK_INTERVAL": "1", "STARTUP_POLL_SECONDS": "1",
             "AGENT_HARNESS_WORKER_ENABLED": "false", **env},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    deadline = time.monotonic() + 20
    while not seen.exists() and time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.1)  # polling a file the stub writes; no event to wait on across processes
    proc.terminate()
    proc.communicate(timeout=20)
    assert seen.exists(), "the embedding server was not started"
    return dict(line.split("=", 1) for line in seen.read_text().splitlines() if "=" in line)


@pytest.mark.parametrize("mode", ["cpu", "gpu_small", " gpu_large ", "clo ud"])
def test_a_private_mode_starts_every_service_offline(tmp_path: pathlib.Path, mode: str) -> None:
    env = _service_env(tmp_path, {"PIPESHUB_AI_MODE": mode})
    assert {k: env.get(k) for k in OFFLINE} == OFFLINE


@pytest.mark.parametrize("mode", [None, "", "cloud", " \tcloud\n"])
def test_cloud_mode_leaves_the_hub_settings_as_they_were(tmp_path: pathlib.Path, mode: str | None) -> None:
    env = _service_env(tmp_path, {} if mode is None else {"PIPESHUB_AI_MODE": mode, "HF_HUB_OFFLINE": ""})
    assert all(env.get(k, "") == "" for k in OFFLINE)
