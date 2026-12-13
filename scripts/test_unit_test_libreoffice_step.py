"""The unit-test workflow's "Install LibreOffice" step ends within its own time limit on every retry path.

The step's script is run as written in `.github/workflows/unit-test.yml`, with `apt-get`, `apt-cache`, `sudo`, `grep` and
`tee` replaced by shims, every network call hanging, and the time bounds scaled down. Whatever path the retries take
(package lists missing or not, a mirror list to rewrite or not), the step must stop with its own error before the
budget it gives the network is spent, so GitHub's step limit never cancels it first.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "unit-test.yml"
STEP = "Install LibreOffice"

# apt-get: a network call (update, or a download) is logged and hangs; an install from the cached .debs alone is logged
# and ends with CACHED_RC; the final install (local files) succeeds.
APT_GET = """#!/bin/bash
for a in "$@"; do
  [ "$a" = update ] && { echo update >> "$APT_LOG"; exec sleep 600; }
  [ "$a" = --download-only ] && { echo download >> "$APT_LOG"; exec sleep 600; }
  [ "$a" = --no-download ] && { echo cached >> "$APT_LOG"; exit "${CACHED_RC:-1}"; }
done
exit 0
"""
CACHE_STEPS = ("Restore the LibreOffice packages", "Save the LibreOffice packages")


def _job_and_step(name: str = STEP) -> tuple[dict, dict]:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    found = [(job, s) for job in jobs.values() for s in job.get("steps", []) if s.get("name") == name]
    assert len(found) == 1, found
    return found[0]


def _step(name: str = STEP) -> dict:
    return _job_and_step(name)[1]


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
    def _run(
        self, *, lists: bool, mirror_list: bool, attempt: int = 2, refresh: int = 1, network: int = 3,
        cached: tuple[str, ...] = (), cached_rc: int = 1,
    ) -> tuple[float, subprocess.CompletedProcess, list[str]]:
        # Without GNU timeout (macOS) every bounded call fails at once and no retry path is exercised.
        if not shutil.which("timeout"):
            self.skipTest("needs GNU timeout, as on the Linux runner")
        job, step = _job_and_step()
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = _shims(Path(tmp), lists=lists, mirror_list=mirror_list)
            log = Path(tmp) / "apt.log"
            log.touch()
            debs = Path(tmp) / "debs"  # what the restore step left
            debs.mkdir()
            for name in cached:
                (debs / name).touch()
            env = {**os.environ, **{k: str(v) for k, v in {**job.get("env", {}), **step.get("env", {})}.items()},
                   "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "ATTEMPT_SECONDS": str(attempt),
                   "REFRESH_SECONDS": str(refresh), "NETWORK_SECONDS": str(network), "KILL_AFTER_SECONDS": "1",
                   "APT_LOG": str(log), "LIBREOFFICE_DEBS": str(debs), "CACHED_RC": str(cached_rc)}
            t0 = time.monotonic()
            # GitHub runs a step's script with `bash -e`.
            done = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, capture_output=True, text=True, timeout=120, check=False)
            return time.monotonic() - t0, done, log.read_text(encoding="utf-8").split()

    def test_every_retry_path_stops_within_the_network_budget(self) -> None:
        for lists in (False, True):
            for mirror_list in (False, True):
                with self.subTest(lists=lists, mirror_list=mirror_list):
                    elapsed, done, _ = self._run(lists=lists, mirror_list=mirror_list)
                    self.assertNotEqual(done.returncode, 0, done.stdout)
                    self.assertIn("::error::", done.stdout + done.stderr)
                    # the budget, plus one kill grace for the command cut at the deadline, plus process start-up
                    self.assertLess(elapsed, 3 + 1 + 1.5, (elapsed, done.stdout))

    def test_a_stalled_refresh_leaves_the_retry_its_share_of_the_budget(self) -> None:
        """A stalled download then a stalled fallback refresh must still reach the second download."""
        # `bounded` reads whole seconds, so a deadline read late in a second loses up to one. Capped, the retry keeps
        # at least one whole second (3 + 1 of 6); a refresh capped at the download's bound (3 + 3) leaves it none.
        _, done, calls = self._run(lists=True, mirror_list=False, attempt=3, refresh=1, network=6)
        self.assertEqual(calls, ["download", "update", "download"], done.stdout)

    def test_the_mirror_fallback_refreshes_lists_the_runner_never_got(self) -> None:
        """No lists and a failed refresh from the runner's mirror: the retry from archive.ubuntu.com needs fresh lists."""
        _, done, calls = self._run(lists=False, mirror_list=True, attempt=1, refresh=1, network=6)
        self.assertEqual(calls, ["update", "download", "update", "download"], done.stdout)

    def test_the_mirror_fallback_refreshes_the_stale_lists_the_image_shipped(self) -> None:
        """The image has lists, but they name versions the archive replaced: the retry refreshes them anyway."""
        _, done, calls = self._run(lists=True, mirror_list=True, attempt=1, refresh=1, network=6)
        self.assertEqual(calls, ["download", "update", "download"], done.stdout)

    def test_a_cache_with_every_package_installs_without_the_network(self) -> None:
        _, done, calls = self._run(lists=True, mirror_list=True, cached=("libreoffice-core.deb",), cached_rc=0)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(calls, ["cached"], done.stdout)

    def test_a_cache_missing_a_package_falls_back_to_the_bounded_download(self) -> None:
        """apt stops before dpkg when a .deb is missing; the download that follows is the one the retries bound."""
        _, done, calls = self._run(lists=True, mirror_list=False, cached=("libreoffice-core.deb",), cached_rc=100)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertEqual(calls[:2], ["cached", "download"], done.stdout)

    def test_an_empty_cache_goes_straight_to_the_download(self) -> None:
        _, _, calls = self._run(lists=True, mirror_list=False)
        self.assertEqual(calls[0], "download")

    def test_the_cache_key_names_the_package_list_and_the_runner_image(self) -> None:
        """A changed package list or runner image is a new key; restore and save name the same files under the same key."""
        job, install = _job_and_step()
        restore, save = (_step(name)["with"] for name in CACHE_STEPS)
        self.assertIn("LIBREOFFICE_PACKAGES", job["env"])
        self.assertIn('"$LIBREOFFICE_PACKAGES"', install["run"])
        image = ("${{ steps.runner-image.outputs.os }}", "${{ steps.runner-image.outputs.version }}")
        for key in (restore["key"], save["key"]):
            for part in ("${{ env.LIBREOFFICE_PACKAGES }}", *image):
                self.assertIn(part, key)
        self.assertEqual(restore["key"], save["key"])
        self.assertEqual(restore["path"], save["path"])
        self.assertTrue(restore["key"].startswith(restore["restore-keys"]))
        self.assertNotIn(image[1], restore["restore-keys"])

    def test_the_runner_image_is_read_from_the_runner_or_the_step_fails(self) -> None:
        """ImageOS and ImageVersion are runner process variables: the env context renders them empty, so a key built from
        it would never change with the image."""
        run = _step("Read the runner image")["run"]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            base = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out)}
            for image in ({}, {"ImageOS": "ubuntu24"}, {"ImageVersion": "20261207.1"}):
                with self.subTest(image=image):
                    done = subprocess.run(["bash", "-e", "-c", run], env={**base, **image}, capture_output=True, text=True,
                                          check=False)
                    self.assertNotEqual(done.returncode, 0)
                    self.assertIn("::error::", done.stdout)
            out.write_text("")
            done = subprocess.run(["bash", "-e", "-c", run], env={**base, "ImageOS": "ubuntu24", "ImageVersion": "20261207.1"},
                                  capture_output=True, text=True, check=False)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(out.read_text().split(), ["os=ubuntu24", "version=20261207.1"])

    def test_the_worst_retry_sequence_leaves_the_last_download_some_budget(self) -> None:
        """Two refreshes and a download, each cut at its cap after its kill grace, must not spend the whole budget."""
        env = _step()["env"]
        attempt, refresh = int(env["ATTEMPT_SECONDS"]), int(env["REFRESH_SECONDS"])
        network, kill_after = int(env["NETWORK_SECONDS"]), int(env["KILL_AFTER_SECONDS"])
        self.assertGreater(network - 2 * (refresh + kill_after) - (attempt + kill_after), 0)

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
