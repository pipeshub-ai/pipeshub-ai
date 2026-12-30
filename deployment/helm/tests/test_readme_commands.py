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
UNINSTALL = re.findall(r"```bash\n(.*?)```", README.split("\n## Uninstall and reinstall\n")[1].split("\n## ")[0], re.S)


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
        for code in (*(block(README, heading) for heading in INSTALLS), *UNINSTALL):
            with self.subTest(block=code.splitlines()[0]):
                for line in code.splitlines():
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
                    # Releases up to 1.3.0 let the first visitor create the administrator.
                    self.assertEqual([d for d in rendered if d["kind"] == "Ingress"], [])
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

    def test_the_cloud_install_is_published_after_the_account_is_created(self) -> None:
        section = README.split("\n### 2b. Cloud (HA)\n")[1].split("\n### ")[0]
        install, forward, publish = re.findall(r"```bash\n(.*?)```", section, re.S)
        self.assertIn("kubectl port-forward", forward)
        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            for name, code in (("install", install), ("publish", publish)):
                seen = Path(tmp, name)
                done = run("bash", f"helm() {{ printf '%s\\0' \"$@\" > '{seen}'; }}\n{code}", str(REPO))
                self.assertEqual(done.returncode, 0, done.stderr)
                calls.append(seen.read_text(encoding="utf-8").split("\0")[:-1])
        first, second = calls
        # Helm lays the new flags over the values the release was installed with.
        self.assertIn("--reset-then-reuse-values", second)
        added = [part for flag, value in zip(second, second[1:]) if flag == "--set" for part in (flag, value)]
        out = subprocess.run(["helm", "template", *first[2:], *added], cwd=REPO, capture_output=True, text=True,
                             timeout=60, check=False)
        self.assertEqual(out.returncode, 0, out.stderr)
        (ingress,) = [d for d in yaml.safe_load_all(out.stdout) if d and d["kind"] == "Ingress"]
        self.assertEqual([r["host"] for r in ingress["spec"]["rules"]], ["pipeshub.example.com"])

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


class EksImageChange(unittest.TestCase):
    def test_moving_to_a_capable_image_replaces_the_released_image_settings(self) -> None:
        """`--reset-then-reuse-values` keeps what the release was installed with, so the upgrade has to override it."""
        section = EKS.split("\n## 11. Upgrades\n")[1].split("\n## ")[0]
        flags = [part for name, value in re.findall(r"`--set ('?)((?:image|securityContext)\.[^`]*?)\1`", section)
                 for part in ("--set", value)]
        back = [f for f in flags if f.endswith(("=none", "=false"))]
        forward = [part for f in flags if f != "--set" and f not in back for part in ("--set", f)]
        with tempfile.TemporaryDirectory() as tmp:
            run("bash", re.search(r"```bash\n(printf .*?)```", EKS, re.S).group(1), tmp)
            out = subprocess.run(
                ["helm", "template", "pipeshub-ai", str(CHART), "-f", str(CHART / "values-eks.yaml"),
                 "-f", str(Path(tmp, "pipeshub-released-image.yaml")), "--set", "hardened=true",
                 "--set", "secretManagement.existingSecrets.enabled=true",
                 "--set", "secretManagement.existingSecrets.appSecretName=pipeshub-ai-secrets",
                 "--set", "config.frontendPublicUrl=https://p.example.com",
                 "--set", "config.allowedOrigins=https://p.example.com", *forward],
                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(out.returncode, 0, out.stderr)
        (app,) = [c for d in yaml.safe_load_all(out.stdout) if d and d["kind"] == "Deployment"
                  and d["metadata"]["name"] == "pipeshub-ai"
                  for c in d["spec"]["template"]["spec"]["containers"] if c["name"] == "pipeshub-ai"]
        self.assertIn("SECRET_KEY_FILE", {e["name"] for e in app["env"]})
        self.assertIs(app["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertEqual(len(back), 2, "the guide also gives the way back")

    def test_the_guide_asks_for_the_helm_its_upgrades_need(self) -> None:
        """`--reset-then-reuse-values` is Helm 3.14."""
        deps = (REPO / "deployment" / "helm" / "aws" / "install-deps.sh").read_text(encoding="utf-8")
        self.assertIn("\nMIN_HELM=3.14.0\n", deps)
        self.assertIn("`helm` 3.14 or newer", EKS)


class UninstallCommand(unittest.TestCase):
    SAVED = "data:\n  secret-key: a2V5\n"

    MISSING = "pipeshub-ai-mongodb was not found and is not in the backup."

    def uninstall(self, shell: str, tmp: str, kubectl: str, code: str = UNINSTALL[0]) -> tuple[bool, str]:
        """Runs the documented block with `kubectl` as the stub's body: did it uninstall, and what did it print."""
        calls = Path(tmp, "helm-calls")
        calls.unlink(missing_ok=True)
        stubs = (f"kubectl() {{ {kubectl}; }}\nhelm() {{ echo \"$*\" >> helm-calls; }}\n"
                 "date() { echo 1; }\n")
        done = run(shell, stubs + code, tmp)
        return calls.exists(), done.stdout

    def test_one_section_says_what_uninstall_keeps_and_deletes(self) -> None:
        self.assertNotIn("\n## Uninstalling\n", README)
        section = " ".join(README.split("\n## Uninstall and reinstall\n")[1].split("\n## ")[0].split())
        for said in ("leaves the Secret the chart wrote", "`<release name>-mongodb`", "goes with its `ExternalSecret`",
                     "Secrets you created stay", "back up the app volume", "reclaim policy"):
            self.assertIn(said, section)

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
                (backup,) = Path(tmp).glob("pipeshub-secrets-*")
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
                asked = Path(tmp, "asked").read_text(encoding="utf-8")
                for word in ("pipeshub-ai-mongodb", "--ignore-not-found"):
                    self.assertIn(word, asked)
                # A second run in the same second, after the Secrets are gone, must leave the only copy alone.
                first = backup.read_text(encoding="utf-8")
                self.assertFalse(self.uninstall(shell, tmp, ":")[0])
                self.assertEqual(backup.read_text(encoding="utf-8"), first)

    def test_with_your_own_secrets_the_mongodb_secret_is_saved_first(self) -> None:
        mongodb = "printf 'data:\\n  mongodb-root-password: cHc=\\n'"
        for shell in SHELLS:
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as tmp:
                self.assertFalse(self.uninstall(shell, tmp, f"{mongodb}; return 1", UNINSTALL[-1])[0])
                self.assertFalse(self.uninstall(shell, tmp, ":", UNINSTALL[-1])[0])
                self.assertTrue(self.uninstall(shell, tmp, mongodb, UNINSTALL[-1])[0])
                saved = [f for f in Path(tmp).glob("pipeshub-mongodb-*") if "mongodb-root-password" in f.read_text()]
                self.assertEqual([stat.S_IMODE(f.stat().st_mode) for f in saved], [0o600] * len(saved))
                self.assertTrue(saved)

    def test_a_saved_mongodb_secret_is_not_reported_missing(self) -> None:
        both = f"printf '{self.SAVED}metadata:\\n  name: pipeshub-ai-mongodb\\n'"
        for shell in SHELLS:
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as tmp:
                went, printed = self.uninstall(shell, tmp, both)
                self.assertTrue(went)
                self.assertNotIn(self.MISSING, printed)


if __name__ == "__main__":
    unittest.main()
