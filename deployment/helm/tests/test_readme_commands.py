"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_readme_commands.py'  (needs helm and PyYAML)

The install and uninstall commands of the chart README and the EKS guide, run in bash and zsh against stubs.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[3]
CHART = REPO / "deployment" / "helm" / "pipeshub-ai"
README = (CHART / "README.md").read_text(encoding="utf-8")
EKS = (REPO / "docs" / "deployment" / "aws-eks.md").read_text(encoding="utf-8")
SHELLS = [s for s in ("bash", "zsh") if shutil.which(s)]


def block(text: str, heading: str) -> str:
    """The first bash block under a heading."""
    return re.search(r"```bash\n(.*?)```", text[text.index(f"\n{heading}\n"):], re.S).group(1)


def run(shell: str, script: str, cwd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([shell, "-c", script], cwd=cwd, capture_output=True, text=True, timeout=60, check=False,
                          env={"PATH": os.environ["PATH"]})


INSTALLS = ("### 2a. Local (single replica)", "### 2b. Cloud (HA)", "### Existing Secrets Example",
            "### External Secrets Example")


class InstallCommands(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not (CHART / "charts").is_dir():
            subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_commands_carry_no_comments(self) -> None:
        """Interactive zsh, the macOS default, does not treat `#` as a comment: an assignment before it is lost."""
        for heading in (*INSTALLS, "## Uninstalling"):
            with self.subTest(block=heading):
                for line in block(README, heading).splitlines():
                    self.assertNotRegex(re.sub(r"'[^']*'|\"[^\"]*\"", "", line), r"(^|\s)#", line)

    def test_a_released_image_gets_a_writable_root_and_the_named_classes(self) -> None:
        """Releases up to 1.3.0 write /app/process_monitor.log at start and exit if they cannot."""
        classes = block(README, "### 2b. Cloud (HA)").split("\nhelm ", 1)[0]
        for heading in INSTALLS:
            for shell in SHELLS:
                with self.subTest(block=heading, shell=shell), tempfile.TemporaryDirectory() as tmp:
                    seen = Path(tmp, "args")
                    stubs = f"kubectl() {{ :; }}\nhelm() {{ printf '%s\\0' \"$@\" > '{seen}'; }}\n"
                    script = stubs + (classes + "\n" if "Secrets" in heading else "") + block(README, heading)
                    done = run(shell, script, str(REPO))
                    self.assertEqual(done.returncode, 0, done.stderr)
                    args = seen.read_text(encoding="utf-8").split("\0")[:-1]
                    self.assertEqual(args[:2], ["upgrade", "--install"])
                    out = subprocess.run(["helm", "template", *args[2:]], cwd=REPO, capture_output=True, text=True,
                                         timeout=60, check=False)
                    self.assertEqual(out.returncode, 0, out.stderr)
                    rendered = [d for d in yaml.safe_load_all(out.stdout) if d]
                    (app,) = [c for d in rendered if d["kind"] == "Deployment" and d["metadata"]["name"] == "pipeshub-ai"
                              for c in d["spec"]["template"]["spec"]["containers"] if c["name"] == "pipeshub-ai"]
                    self.assertIs(app["securityContext"]["readOnlyRootFilesystem"], False)
                    # image.capabilities=none: a released image reads the variable, not a key file.
                    env = {e["name"] for e in app["env"]}
                    self.assertIn("SECRET_KEY", env)
                    self.assertNotIn("SECRET_KEY_FILE", env)
                    if "Secrets" in heading:
                        # A store that makes a Secret of its own gets a random password the app does not have.
                        made = {d["metadata"]["name"] for d in rendered if d["kind"] == "Secret"}
                        self.assertFalse(made & {"pipeshub-ai-mongodb", "pipeshub-ai-redis"}, made)
                    if "Local" not in heading:
                        self.assertIn("persistence.storageClass=rook-cephfs", args)

    def test_the_eks_guide_keeps_the_released_image_settings(self) -> None:
        write = re.search(r"```bash\n(printf .*?)```", EKS, re.S).group(1)
        for shell in SHELLS:
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(run(shell, write, tmp).returncode, 0)
                values = yaml.safe_load(Path(tmp, "pipeshub-released-image.yaml").read_text(encoding="utf-8"))
                self.assertEqual(values["image"]["capabilities"], "none")
                self.assertIs(values["securityContext"]["readOnlyRootFilesystem"], False)
        # The variable replaces what was exported, so every later command has to list the file again.
        for value in re.findall(r'PIPESHUB_EXTRA_VALUES="([^"]*)"', EKS):
            self.assertIn("pipeshub-released-image.yaml", value)


class UpgradeCommands(unittest.TestCase):
    def test_upgrades_take_the_charts_new_defaults(self) -> None:
        for name, text in (("README", README), ("EKS guide", EKS)):
            for code in re.findall(r"```bash\n(.*?)```", text, re.S):
                with self.subTest(doc=name, block=code.splitlines()[0]):
                    self.assertNotIn("--reuse-values", code)


class UninstallCommand(unittest.TestCase):
    SAVED = "data:\n  secret-key: a2V5\n"

    MISSING = "pipeshub-ai-mongodb was not found and is not in the backup."

    def uninstall(self, shell: str, tmp: str, kubectl: str, stamp: str = "1") -> tuple[bool, str]:
        """Runs the documented block with `kubectl` as the stub's body: did it uninstall, and what did it print."""
        calls = Path(tmp, "helm-calls")
        calls.unlink(missing_ok=True)
        stubs = (f"kubectl() {{ {kubectl}; }}\nhelm() {{ echo \"$*\" >> helm-calls; }}\n"
                 f"date() {{ echo {stamp}; }}\n")
        done = run(shell, stubs + block(README, "## Uninstalling"), tmp)
        return calls.exists(), done.stdout

    def test_nothing_is_uninstalled_unless_the_key_was_saved(self) -> None:
        cases = {"the read fails": f"printf '{self.SAVED}'; return 1", "nothing is found": ":",
                 "no key in what is saved": "printf 'data:\\n  mongodb-passwords: cHc=\\n'"}
        for name, kubectl in cases.items():
            for shell in SHELLS:
                with self.subTest(case=name, shell=shell), tempfile.TemporaryDirectory() as tmp:
                    self.assertFalse(self.uninstall(shell, tmp, kubectl)[0])

    def test_a_saved_key_is_private_and_then_uninstalls(self) -> None:
        for shell in SHELLS:
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as tmp:
                saved = f"echo \"$*\" >> asked; printf '{self.SAVED}'"
                went, printed = self.uninstall(shell, tmp, saved)
                self.assertTrue(went)
                self.assertIn(self.MISSING, printed)
                (backup,) = Path(tmp).glob("pipeshub-secrets-*.yaml")
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
                asked = Path(tmp, "asked").read_text(encoding="utf-8")
                for word in ("pipeshub-ai-mongodb", "--ignore-not-found"):
                    self.assertIn(word, asked)
                # A second run, after the Secrets are gone, must leave the only copy alone.
                first = backup.read_text(encoding="utf-8")
                self.assertFalse(self.uninstall(shell, tmp, ":", stamp="2")[0])
                self.assertEqual(backup.read_text(encoding="utf-8"), first)

    def test_a_saved_mongodb_secret_is_not_reported_missing(self) -> None:
        both = f"printf '{self.SAVED}metadata:\\n  name: pipeshub-ai-mongodb\\n'"
        for shell in SHELLS:
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as tmp:
                went, printed = self.uninstall(shell, tmp, both)
                self.assertTrue(went)
                self.assertNotIn(self.MISSING, printed)


if __name__ == "__main__":
    unittest.main()
