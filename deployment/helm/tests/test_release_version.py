"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_release_version.py'  (no helm, no network)

Without an image tag the chart runs its appVersion, so a release has to set it. The release-prepare workflow writes it and
release-publish refuses a stable release whose chart names another version. Nothing else in the chart or the AWS scripts
repeats the version. The workflows' own scripts are run here, against a copy of Chart.yaml and a stand-in for gh.
"""

from __future__ import annotations

import base64
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
CHART = ROOT / "deployment" / "helm" / "pipeshub-ai"
APP_VERSION = yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))["appVersion"]
CHART_PATH = "deployment/helm/pipeshub-ai/Chart.yaml"

# Answers what the script asks of the API and keeps the file each PUT sends.
GH = r"""#!/usr/bin/env bash
case "$*" in
  *"-X PUT"*Chart.yaml*) for a in "$@"; do [[ "$a" != content=* ]] || printf '%s' "${a#content=}" > "$OUT/chart.b64"; done; echo chart-commit ;;
  *"-X PUT"*) echo heads-commit; echo put >> "$OUT/heads" ;;
  *vnd.github.raw*) cat "$CHART_SOURCE" ;;
  *"/git/ref/heads/"*) exit 1 ;;
  *"/git/refs"*"refs/heads/"*sha=*) printf '%s\n' "$*" >> "$OUT/refs" ;;
  *"--jq .sha"*) echo blob ;;
esac
"""


def job(workflow: str, name: str) -> dict[str, Any]:
    text = (ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
    return yaml.safe_load(text)["jobs"][name]


def script(workflow: str, name: str, needle: str) -> str:
    found = [s["run"] for s in job(workflow, name)["steps"] if needle in s.get("run", "")]
    assert len(found) == 1, (workflow, name, needle, len(found))
    return found[0]


class ReleaseVersion(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        chart = self.dir / CHART_PATH
        chart.parent.mkdir(parents=True)
        chart.write_text((CHART / "Chart.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    def run_script(self, text: str, **env: str) -> subprocess.CompletedProcess[str]:
        output = self.dir / "output"
        output.write_text("", encoding="utf-8")
        return subprocess.run(["bash", "-e", "-c", text], cwd=self.dir, capture_output=True, text=True, timeout=60, check=False,
                              env={**os.environ, "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(self.dir), **env})

    def test_publish_refuses_a_release_the_chart_does_not_run(self) -> None:
        check = script("release-publish.yml", "resolve", "Chart.yaml")
        self.assertEqual(self.run_script(check, VERSION=APP_VERSION).returncode, 0)
        done = self.run_script(check, VERSION="99.0.0")
        self.assertEqual(done.returncode, 1)
        self.assertIn('is not "99.0.0"', done.stdout)

    def test_prepare_changes_the_chart_for_a_stable_release_only(self) -> None:
        look = script("release-prepare.yml", "record", "Chart.yaml")
        for version, changed in ((APP_VERSION, "false"), ("99.0.0", "true"), ("99.0.0-beta.1", "false")):
            with self.subTest(version=version):
                self.assertEqual(self.run_script(look, VERSION=version).returncode, 0)
                self.assertEqual((self.dir / "output").read_text(encoding="utf-8"), f"changed={changed}\n")

    def test_prepare_writes_the_version_the_publish_check_accepts(self) -> None:
        gh = self.dir / "bin" / "gh"
        gh.parent.mkdir()
        gh.write_text(GH, encoding="utf-8")
        gh.chmod(0o755)
        done = self.run_script(
            script("release-prepare.yml", "open-pr", "Chart.yaml"), PATH=f"{gh.parent}:{os.environ['PATH']}", OUT=str(self.dir),
            CHART_SOURCE=str(self.dir / CHART_PATH), VERSION="99.0.0", BASE="main", BASE_SHA="base", RUN_URL="run",
            GITHUB_REPOSITORY="o/r", GITHUB_RUN_ID="1", HEADS_CHANGED="false", CHART_CHANGED="true")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.dir / "heads").exists(), "released_heads.json was already current")
        self.assertIn("sha=chart-commit", (self.dir / "refs").read_text(encoding="utf-8"))
        before = (self.dir / CHART_PATH).read_text(encoding="utf-8")
        after = base64.b64decode((self.dir / "chart.b64").read_text(encoding="utf-8")).decode()
        self.assertEqual(after, before.replace(f'appVersion: "{APP_VERSION}"', 'appVersion: "99.0.0"'))
        (self.dir / CHART_PATH).write_text(after, encoding="utf-8")
        self.assertEqual(self.run_script(script("release-publish.yml", "resolve", "Chart.yaml"), VERSION="99.0.0").returncode, 0)

    def test_no_preset_pins_an_older_release(self) -> None:
        for preset in ("values.yaml", "values-cloud.yaml", "values-eks.yaml"):
            with self.subTest(preset=preset):
                values = yaml.safe_load((CHART / preset).read_text(encoding="utf-8"))
                self.assertFalse(values["image"].get("tag"), "image.tag")
                self.assertFalse(values.get("config", {}).get("sandboxDockerImage"), "config.sandboxDockerImage")

    def test_the_aws_scripts_default_to_the_chart_release(self) -> None:
        auth = ROOT / "deployment" / "helm" / "aws" / "registry-auth.sh"
        done = self.run_script(f'die() {{ echo "$*" >&2; exit 1; }}; source "{auth}"; parse_image_ref acme/app; echo "$IMAGE_TAG"')
        self.assertEqual(done.stdout.strip(), f"{APP_VERSION}-slim", done.stderr)


if __name__ == "__main__":
    unittest.main()
