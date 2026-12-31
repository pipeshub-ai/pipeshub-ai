"""Run: python3 -m unittest discover -s scripts -p 'test_release_changelog_workflow.py'

The credential check of release-changelog.yml: its generate job runs it before the patch is uploaded.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release-changelog.yml"


class ChangelogPatch(unittest.TestCase):
    def setUp(self) -> None:
        self.steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["generate"]["steps"]
        self.names = [step.get("name") for step in self.steps]

    def saved(self, text: bytes) -> tuple[subprocess.CompletedProcess[str], bool]:
        """The result of the save step on a changelog with this text, and whether it left a patch to upload."""
        with tempfile.TemporaryDirectory() as tmp:
            repo, temp = Path(tmp, "repo"), Path(tmp, "temp")
            (repo / "changelog").mkdir(parents=True)
            temp.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "CHANGELOG.md").write_text("# Changelog\n")
            (repo / "changelog" / "1.4.0.md").write_bytes(text)
            script = self.steps[self.names.index("Save the changelog edits as a patch")]["run"]
            done = subprocess.run(["bash", "-e", "-c", script], cwd=repo, env={**os.environ, "RUNNER_TEMP": str(temp)},
                                  capture_output=True, text=True, timeout=60)
            return done, (temp / "changelog.patch").exists()

    def test_a_credential_stops_the_job_before_the_upload(self) -> None:
        self.assertLess(self.names.index("Save the changelog edits as a patch"), self.names.index("Upload the patch"))
        token = b"ghs_" + b"a" * 36
        # Also ahead of more text than a pipe holds, and in a file git takes for binary.
        for text in (b"see " + token + b"\n", token + b"\n" + b"more text\n" * 50_000, b"\0\xff" + token + b"\n"):
            with self.subTest(text=text[:50]):
                done, patch = self.saved(text)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertFalse(patch)
                self.assertNotIn(token.decode(), done.stdout + done.stderr)

    def test_an_ordinary_changelog_is_saved(self) -> None:
        done, patch = self.saved(b"## 1.4.0\n- faster search\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(patch)

    def test_the_agent_reads_only_the_checkout_without_its_git_folder(self) -> None:
        (agent,) = [step for step in self.steps if "claude-code-action" in step.get("uses", "")]
        permissions = json.loads(agent["with"]["settings"])["permissions"]
        self.assertTrue(permissions["blockReadsOutsideWorkingDirectories"])
        self.assertIn("Read(./.git/**)", permissions["deny"])


if __name__ == "__main__":
    unittest.main()
