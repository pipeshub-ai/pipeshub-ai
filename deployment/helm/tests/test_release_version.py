"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_release_version.py'  (no helm, no network)

Without an image tag the chart runs its appVersion, which each release sets. Nothing else in the chart or the AWS scripts repeats
the version.
"""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
CHART = ROOT / "deployment" / "helm" / "pipeshub-ai"
APP_VERSION = yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))["appVersion"]


class ReleaseVersion(unittest.TestCase):
    def test_no_preset_pins_an_older_release(self) -> None:
        for preset in ("values.yaml", "values-cloud.yaml", "values-eks.yaml"):
            with self.subTest(preset=preset):
                values = yaml.safe_load((CHART / preset).read_text(encoding="utf-8"))
                self.assertFalse(values["image"].get("tag"), "image.tag")
                self.assertFalse(values.get("config", {}).get("sandboxDockerImage"), "config.sandboxDockerImage")

    def test_the_aws_scripts_default_to_the_chart_release(self) -> None:
        auth = ROOT / "deployment" / "helm" / "aws" / "registry-auth.sh"
        text = f'die() {{ echo "$*" >&2; exit 1; }}; source "{auth}"; parse_image_ref acme/app; echo "$IMAGE_TAG"'
        done = subprocess.run(["bash", "-e", "-c", text], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.stdout.strip(), f"{APP_VERSION}-slim", done.stderr)


if __name__ == "__main__":
    unittest.main()
