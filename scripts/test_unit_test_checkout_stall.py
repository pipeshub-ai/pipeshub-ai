"""A repository fetch that stalls in the unit-test workflow fails, so that actions/checkout tries it again.

git is run with the variables `.github/workflows/unit-test.yml` sets, the time scaled down, against a server that starts
its answer and then sends nothing. Without them git waits until the job's own time limit.
"""

from __future__ import annotations

import http.server
import os
import subprocess
import threading
import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "unit-test.yml"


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

    def test_the_retries_end_before_any_jobs_time_limit(self) -> None:
        """Three stalled attempts, each a minute, with checkout's pauses of at most 20 s between them."""
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        spent = 3 * int(workflow["env"]["GIT_HTTP_LOW_SPEED_TIME"]) + 2 * 20
        limits = {name: job["timeout-minutes"] for name, job in workflow["jobs"].items() if "timeout-minutes" in job}
        self.assertTrue(limits)
        self.assertEqual([name for name, minutes in limits.items() if minutes * 60 <= spent], [])


if __name__ == "__main__":
    unittest.main()
