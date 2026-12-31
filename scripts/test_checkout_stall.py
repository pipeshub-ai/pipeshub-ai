"""A repository fetch that stalls in a pull request's workflow fails, so that actions/checkout tries it again.

git is run with the variables `.github/workflows/unit-test.yml` sets, the time scaled down, against a server that starts
its answer and then sends nothing. Without them git waits until the job's own time limit. Every other workflow of a pull request that checks out the
repository must set the same two.
"""

from __future__ import annotations

import http.server
import os
import subprocess
import threading
import unittest
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "unit-test.yml"
SETTINGS = ("GIT_HTTP_LOW_SPEED_LIMIT", "GIT_HTTP_LOW_SPEED_TIME")


def _pull_request_workflows() -> dict[str, dict]:
    """The workflows a pull request runs, itself or through another one, that check out the repository."""
    found = {}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        workflow = yaml.safe_load(text)
        triggers = workflow.get("on", workflow.get(True))      # YAML 1.1 reads the key `on` as true
        names = {triggers} if isinstance(triggers, str) else set(triggers)
        if "actions/checkout@" in text and names & {"pull_request", "pull_request_target", "workflow_call"}:
            found[path.name] = workflow
    return found


class Stalled(http.server.BaseHTTPRequestHandler):
    """Begins the answer to every request and never ends it."""

    release = threading.Event()

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/x-git-upload-pack-advertisement")
        self.send_header("Content-Length", "1000")
        self.end_headers()
        self.wfile.write(b"001e# service=git-upload-pack\n")
        self.release.wait(120)

    def log_message(self, *_args: object) -> None: ...


class TestCheckoutStall(unittest.TestCase):
    def test_git_gives_up_on_a_stalled_fetch(self) -> None:
        env = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["env"]
        self.assertGreater(int(env["GIT_HTTP_LOW_SPEED_TIME"]), 0, "0 turns the limit off, and the test below sets its own time")
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stalled)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(Stalled.release.set)
        # The workflow's limit, reached after a second instead of its minute; no proxy between git and the server.
        fetch = subprocess.run(
            ["git", "ls-remote", f"http://127.0.0.1:{server.server_port}/repo.git"],
            env={"PATH": os.environ["PATH"], "HOME": "/nonexistent", "GIT_TERMINAL_PROMPT": "0",
                 "GIT_CONFIG_NOSYSTEM": "1", **env, "GIT_HTTP_LOW_SPEED_TIME": "1"},
            capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertNotEqual(fetch.returncode, 0)
        self.assertIn("too slow", fetch.stderr)

    def test_every_workflow_of_a_pull_request_gives_up_on_a_stalled_fetch(self) -> None:
        workflows = _pull_request_workflows()
        want = {name: workflows["unit-test.yml"]["env"][name] for name in SETTINGS}
        without = [name for name, workflow in workflows.items()
                   if {key: (workflow.get("env") or {}).get(key) for key in SETTINGS} != want]
        self.assertEqual(without, [], f"add to the workflow's own `env`: {want}")

    def test_the_retries_end_before_any_jobs_time_limit(self) -> None:
        """Three stalled attempts, each a minute, with checkout's pauses of at most 20 s between them."""
        for name, workflow in _pull_request_workflows().items():
            spent = 3 * int(workflow["env"]["GIT_HTTP_LOW_SPEED_TIME"]) + 2 * 20
            short = [job for job, spec in workflow["jobs"].items()
                     if isinstance(limit := spec.get("timeout-minutes"), int) and limit * 60 <= spent
                     and any("actions/checkout@" in str(step.get("uses")) for step in spec.get("steps", []))]
            self.assertEqual(short, [], name)


if __name__ == "__main__":
    unittest.main()
