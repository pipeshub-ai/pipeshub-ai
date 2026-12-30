"""Run from the repository root: python3 -m unittest discover -s deployment/platforms/tests"""

import fnmatch
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "tests"))

from mutations import MUTATIONS  # noqa: E402
from rules import COMPOSE_FILES, SECRETS, check, compose_config, environment_for  # noqa: E402


def need_docker(case):
    if not shutil.which("docker"):
        if os.environ.get("CI"):
            case.fail("docker is required in CI")
        case.skipTest("docker is not installed")


class Templates(unittest.TestCase):
    def test_the_templates_keep_every_rule(self):
        need_docker(self)
        self.assertEqual(list(check(HERE)), [])

    def test_a_missing_secret_stops_the_deployment(self):
        need_docker(self)
        for secret in SECRETS:
            with self.subTest(secret=secret):
                env = environment_for("compose.yaml")
                del env[secret]
                result = compose_config(HERE / "compose.yaml", env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(secret, result.stderr)

    def test_portainer_reads_a_file_that_exists(self):
        template = yaml.safe_load((HERE / "portainer/templates.json").read_text())["templates"][0]
        self.assertTrue((HERE.parents[1] / template["repository"]["stackfile"]).is_file())


def crlf(root):
    path = root / "coolify/pipeshub.yaml"
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))


def left_over(root):
    shutil.copy(root / "coolify/pipeshub.yaml", root / "coolify/old.yaml")


class EveryBreakIsCaught(unittest.TestCase):
    """Each rule, broken in a copy and regenerated, must be reported."""

    def copy(self, scratch, name):
        root = Path(scratch) / re.sub(r"\W+", "_", name) / "deployment/platforms"
        shutil.copytree(HERE, root, ignore=shutil.ignore_patterns("__pycache__"))
        return root

    def test_every_break_is_reported(self):
        need_docker(self)
        with tempfile.TemporaryDirectory() as scratch:
            self.assertEqual(list(check(self.copy(scratch, "control"))), [])
            for name, file, old, new in MUTATIONS:
                with self.subTest(broken=name):
                    root = self.copy(scratch, name)
                    text = (root / file).read_text(encoding="utf-8")
                    self.assertIn(old, text, "the break no longer applies: update mutations.py")
                    (root / file).write_text(text.replace(old, new, 1), encoding="utf-8")
                    # A generator that refuses leaves stale files, which check() reports.
                    subprocess.run([sys.executable, "-B", str(root / "generate.py")], capture_output=True)
                    self.assertIsNotNone(next(check(root), None), f"not caught: {name}")

    def test_changed_line_endings_and_left_over_files_fail_the_drift_check(self):
        with tempfile.TemporaryDirectory() as scratch:
            for damage in (crlf, left_over):
                with self.subTest(damage=damage.__name__):
                    root = self.copy(scratch, damage.__name__)
                    damage(root)
                    command = [sys.executable, "-B", str(root / "generate.py"), "--check"]
                    self.assertEqual(subprocess.run(command, capture_output=True).returncode, 1)


class Guides(unittest.TestCase):
    """The pinned release lets the first visitor become administrator, so no guide may publish the app before that."""

    def test_the_account_is_created_before_the_app_gets_a_public_address(self):
        for name in ("coolify.md", "dokploy.md", "portainer.md", "hostinger.md"):
            with self.subTest(guide=name):
                text = (HERE / name).read_text()
                marks = [
                    "**Do not add a domain or a proxy yet.**",
                    "**Deploy",
                    "ssh -N -L 3000:127.0.0.1:3100 ",
                    "administrator account",
                    "**Only after the account exists**",
                ]
                positions = []
                start = text.find("## Steps")
                self.assertGreaterEqual(start, 0, "no Steps section")
                for mark in marks:
                    at = text.find(mark, start)
                    self.assertGreaterEqual(at, 0, f"missing or out of order: {mark}")
                    positions.append(at)
                    start = at
                # The template trusts no proxy, so the step that adds one must say so.
                self.assertIn("`TRUST_PROXY` to", text[start:], "the proxy step does not set TRUST_PROXY")

    def test_no_variant_publishes_a_public_address(self):
        for name in COMPOSE_FILES:
            with self.subTest(file=name):
                text = (HERE / name).read_text()
                self.assertNotIn("SERVICE_URL_", text)
                self.assertNotIn("SERVICE_FQDN_", text)
                self.assertIn("${APP_BIND_ADDRESS:-127.0.0.1}:${APP_PORT:-3100}:3000", text)
        template = tomllib.loads((HERE / "dokploy/template.toml").read_text())
        self.assertEqual(template["config"].get("domains", []), [])


class Secrets(unittest.TestCase):
    def test_dokploy_secrets_come_from_a_secure_generator(self):
        # ${password:N} uses Math.random() in Dokploy; ${hash:N} is hex from randomBytes.
        variables = tomllib.loads((HERE / "dokploy/template.toml").read_text())["variables"]
        for name, value in variables.items():
            with self.subTest(variable=name):
                self.assertRegex(value, r"^\$\{hash:(32|64)\}$")


class Workflow(unittest.TestCase):
    def test_it_runs_when_anything_it_reads_changes(self):
        repo = HERE.parents[1]
        workflow = repo / ".github/workflows/platform-templates.yml"
        # YAML 1.1 reads the key `on` as true.
        paths = yaml.safe_load(workflow.read_text())[True]["pull_request"]["paths"]
        requirements = "backend/python/requirements"
        installer = (repo / requirements / "install.sh").read_text()
        read = {f"{requirements}/install.sh", f".github/workflows/{workflow.name}"}
        read |= {f"{requirements}/{n}" for n in re.findall(r'"\$here/([a-z]+\.lock)"', installer) if n != "vcs.lock"}
        read |= {f"{requirements}/tools.lock"}
        read |= {"backend/python/pyproject.toml"} if "../pyproject.toml" in installer else set()
        read |= {p.relative_to(repo).as_posix() for p in HERE.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
        self.assertEqual([f for f in sorted(read) if not any(fnmatch.fnmatch(f, p) for p in paths)], [])


if __name__ == "__main__":
    unittest.main()
