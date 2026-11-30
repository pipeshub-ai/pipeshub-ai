"""The unit-test workflow's "Install LibreOffice" step ends within its own time limit on every retry path.

The step's script is run as written in `.github/workflows/unit-test.yml`, with `apt-get`, `apt-cache`, `sudo`, `grep` and
`tee` replaced by shims, every network call hanging, and the time bounds scaled down. Whatever path the retries take
(package lists missing or not, a mirror list to rewrite or not), the step must stop with its own error before the
budget it gives the network is spent, so GitHub's step limit never cancels it first.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "unit-test.yml"
STEP = "Install LibreOffice"

# apt-get: a network call (update, or a download) hangs; the final install (local files) succeeds.
APT_GET = """#!/bin/bash
for a in "$@"; do [ "$a" = update ] || [ "$a" = --download-only ] && exec sleep 600; done
exit 0
"""


def _step() -> dict:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    steps = [s for job in jobs.values() for s in job.get("steps", []) if s.get("name") == STEP]
    assert len(steps) == 1, steps
    return steps[0]


def _shims(root: Path, *, lists: bool, mirror_list: bool) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir()
    shims = {
        "sudo": '#!/bin/bash\nexec "$@"\n',
        "apt-get": APT_GET,
        "apt-cache": f"#!/bin/bash\nexit {0 if lists else 1}\n",
        "tee": "#!/bin/bash\ncat >/dev/null\n",
        # Only the step's probe of the apt sources reads /etc/apt; every other grep is the real one.
        "grep": '#!/bin/bash\ncase "$*" in *apt-mirrors.txt*) exit ' + ("0" if mirror_list else "1") + ';; esac\n'
                'exec /bin/grep "$@"\n',
    }
    for name, body in shims.items():
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return bin_dir


class LibreOfficeStepTest(unittest.TestCase):
    def _run(self, *, lists: bool, mirror_list: bool, attempt: int = 2, network: int = 3) -> tuple[float, subprocess.CompletedProcess]:
        step = _step()
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = _shims(Path(tmp), lists=lists, mirror_list=mirror_list)
            env = {**os.environ, **{k: str(v) for k, v in step.get("env", {}).items()},
                   "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "ATTEMPT_SECONDS": str(attempt),
                   "NETWORK_SECONDS": str(network), "KILL_AFTER_SECONDS": "1"}
            t0 = time.monotonic()
            # GitHub runs a step's script with `bash -e`.
            done = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, capture_output=True, text=True, timeout=120, check=False)
            return time.monotonic() - t0, done

    def test_every_retry_path_stops_within_the_network_budget(self) -> None:
        for lists in (False, True):
            for mirror_list in (False, True):
                with self.subTest(lists=lists, mirror_list=mirror_list):
                    elapsed, done = self._run(lists=lists, mirror_list=mirror_list)
                    self.assertNotEqual(done.returncode, 0, done.stdout)
                    self.assertIn("::error::", done.stdout + done.stderr)
                    # the budget, plus one kill grace for the command cut at the deadline, plus process start-up
                    self.assertLess(elapsed, 3 + 1 + 1.5, (elapsed, done.stdout))

    def test_the_step_limit_covers_the_network_budget_and_the_install(self) -> None:
        step = _step()
        network, kill_after = int(step["env"]["NETWORK_SECONDS"]), int(step["env"]["KILL_AFTER_SECONDS"])
        install_reserve = 90                       # the install reads local files: dpkg on ~110 MB of packages
        self.assertLessEqual(network + kill_after + install_reserve, int(step["timeout-minutes"]) * 60)

    def test_every_time_bound_the_step_declares_is_the_one_its_script_reads(self) -> None:
        """A bound that is declared but never read (or read but never declared) makes the step's limit arithmetic wrong."""
        step = _step()
        declared = {name for name in step["env"] if name.endswith("_SECONDS")}
        read = set(re.findall(r"\$\{?([A-Z_]+_SECONDS)\b", step["run"]))
        self.assertEqual(declared, read)

    def test_the_scripts_comments_state_no_number_the_script_does_not_read(self) -> None:
        """Comments name the bounds instead of restating their values, so no comment can drift from them."""
        step = _step()
        values = {str(v) for v in step["env"].values()}
        comments = [line.strip() for line in step["run"].splitlines() if line.strip().startswith("#")]
        stray = {n for line in comments for n in re.findall(r"\b\d+\b", line)} - values
        self.assertEqual(stray, set(), comments)


if __name__ == "__main__":
    unittest.main()
