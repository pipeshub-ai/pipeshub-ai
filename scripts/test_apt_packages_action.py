"""The apt-packages action ends within the time limit of every step that uses it, on every retry path.

The script of its install step is run as written in `.github/actions/apt-packages/action.yml`, with `apt-get`,
`apt-cache`, `sudo`, `grep` and `tee` replaced by shims, every network call hanging, and the time bounds scaled down.
Whatever path the retries take (package lists missing or not, a mirror list to rewrite or not), the step must stop with
its own error before the budget it gives the network is spent, so GitHub's step limit never cancels it first.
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

GITHUB = Path(__file__).resolve().parents[1] / ".github"
ACTION = GITHUB / "actions" / "apt-packages" / "action.yml"
STEP = "Install the packages"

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
CACHE_STEPS = ("Restore the packages", "Save the packages")


def _action() -> dict:
    return yaml.safe_load(ACTION.read_text(encoding="utf-8"))


def _step(name: str = STEP) -> dict:
    found = [s for s in _action()["runs"]["steps"] if s["name"] == name]
    assert len(found) == 1, found
    return found[0]


def _uses() -> list[tuple[str, dict, dict[str, str]]]:
    """Every workflow step that uses the action: where it is, the step, and its inputs with the action's defaults."""
    defaults = {name: spec["default"] for name, spec in _action()["inputs"].items() if "default" in spec}
    out = []
    for path in sorted((GITHUB / "workflows").glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        if "./.github/actions/apt-packages" not in text:
            continue
        for job_name, job in yaml.safe_load(text)["jobs"].items():
            out += [(f"{path.name} {job_name}: {step['name']}", step, {**defaults, **step["with"]})
                    for step in job.get("steps", []) if step.get("uses") == "./.github/actions/apt-packages"]
    return out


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


class AptPackagesActionTest(unittest.TestCase):
    def _run(
        self, *, lists: bool, mirror_list: bool, attempt: int = 2, refresh: int = 1, network: int = 3,
        cached: tuple[str, ...] = (), cached_rc: int = 1,
    ) -> tuple[float, subprocess.CompletedProcess, list[str]]:
        # Without GNU timeout (macOS) every bounded call fails at once and no retry path is exercised.
        if not shutil.which("timeout"):
            self.skipTest("needs GNU timeout, as on the Linux runner")
        step = _step()
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = _shims(Path(tmp), lists=lists, mirror_list=mirror_list)
            log = Path(tmp) / "apt.log"
            log.touch()
            debs = Path(tmp) / "debs"  # what the restore step left
            debs.mkdir()
            for name in cached:
                (debs / name).touch()
            env = {**os.environ, "NAME": "tool", "PACKAGES": "tool-a tool-b", "DEBS": str(debs),
                   "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "ATTEMPT_SECONDS": str(attempt),
                   "REFRESH_SECONDS": str(refresh), "NETWORK_SECONDS": str(network), "KILL_AFTER_SECONDS": "1",
                   "APT_LOG": str(log), "CACHED_RC": str(cached_rc)}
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
        _, done, calls = self._run(lists=True, mirror_list=True, cached=("tool-a.deb",), cached_rc=0)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(calls, ["cached"], done.stdout)

    def test_a_cache_missing_a_package_falls_back_to_the_bounded_download(self) -> None:
        """apt stops before dpkg when a .deb is missing; the download that follows is the one the retries bound."""
        _, done, calls = self._run(lists=True, mirror_list=False, cached=("tool-a.deb",), cached_rc=100)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertEqual(calls[:2], ["cached", "download"], done.stdout)

    def test_an_empty_cache_goes_straight_to_the_download(self) -> None:
        _, _, calls = self._run(lists=True, mirror_list=False)
        self.assertEqual(calls[0], "download")

    def test_the_cache_key_names_the_package_list_and_the_runner_image(self) -> None:
        """A changed package list or runner image is a new key; restore and save name the same files under the same key."""
        env = _step()["env"]
        self.assertEqual(env["PACKAGES"], "${{ inputs.packages }}")
        restore, save = (_step(name)["with"] for name in CACHE_STEPS)
        image = ("${{ steps.runner-image.outputs.os }}", "${{ steps.runner-image.outputs.version }}")
        for part in ("${{ inputs.name }}", "${{ inputs.packages }}", *image):
            self.assertIn(part, restore["key"])
        self.assertEqual(restore["key"], save["key"])
        self.assertEqual(restore["path"], save["path"])
        self.assertEqual(restore["path"], env["DEBS"] + "/*.deb")
        self.assertTrue(restore["key"].startswith(restore["restore-keys"]))
        self.assertNotIn(image[1], restore["restore-keys"])

    def test_only_a_run_outside_a_pull_request_saves_the_cache(self) -> None:
        self.assertIn("github.event_name != 'pull_request'", _step("Save the packages")["if"])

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
        kill_after = int(_step()["env"]["KILL_AFTER_SECONDS"])
        for where, _, given in _uses():
            with self.subTest(where):
                attempt, refresh = int(given["attempt-seconds"]), int(given["refresh-seconds"])
                spent = 2 * (refresh + kill_after) + (attempt + kill_after)
                self.assertGreater(int(given["network-seconds"]) - spent, 0)

    def test_the_limit_of_each_step_covers_the_network_budget_and_the_install(self) -> None:
        kill_after = int(_step()["env"]["KILL_AFTER_SECONDS"])
        install_reserve = 90                       # the install reads local files: dpkg on ~110 MB of packages
        for where, step, given in _uses():
            with self.subTest(where):
                self.assertLessEqual(int(given["network-seconds"]) + kill_after + install_reserve,
                                     int(step["timeout-minutes"]) * 60)

    def test_steps_that_install_the_same_thing_share_its_cache(self) -> None:
        """The key names the list, so two lists under one name would keep two caches of nearly the same packages."""
        lists: dict[str, set[str]] = {}
        for _, _, given in _uses():
            self.assertEqual(given["packages"], " ".join(given["packages"].split()))
            lists.setdefault(given["name"], set()).add(given["packages"])
        self.assertEqual({name: len(found) for name, found in lists.items()}, {"libreoffice": 1, "tesseract": 1})

    def test_the_unit_tests_install_tesseract_with_the_action_wherever_they_need_it(self) -> None:
        """A plain apt-get install of it has no second mirror: a slow one used up the step's time."""
        workflow = (GITHUB / "workflows" / "unit-test.yml").read_text(encoding="utf-8")
        plain = [step["name"] for job in yaml.safe_load(workflow)["jobs"].values() for step in job.get("steps", [])
                 if re.search(r"apt-get install[^#]*(tesseract|libreoffice)", step.get("run", ""), re.DOTALL)]
        self.assertEqual(plain, [])
        self.assertEqual(sum(given["name"] == "tesseract" for _, _, given in _uses()), 2)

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
