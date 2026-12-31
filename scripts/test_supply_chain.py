"""Supply-chain rules (SEC-SC-07..11): each is shown to fail on a seeded bad case and to pass on this repository.

Run: python3 -m unittest discover -s scripts -p 'test_supply_chain.py'
backend/python/tests/cohesion/test_sec_sc_supply_chain.py collects these same cases into the pytest gate.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import supply_chain as sc  # noqa: E402

H1, H2, H3 = "a" * 64, "b" * 64, "c" * 64
REAL_REPO = Path(__file__).resolve().parent.parent

PYPROJECT = """\
[project]
name = "fixture"
version = "0"
requires-python = ">=3.12"
dependencies = [
    "requests==2.34.2",
    "litellm>=1.79.2,<1.107",
    "etcd3 @ git+https://github.com/kragniz/python-etcd3.git@e58a899579ba416449c4e225b61f039457c8072a",
]

[project.optional-dependencies]
dev = ["pytest"]

[tool.uv]
exclude-dependencies = ["cchardet"]
"""


def _pin(name: str, version: str, *hashes: str) -> str:
    return f"{name}=={version} \\\n" + " \\\n".join(f"    --hash=sha256:{h}" for h in hashes) + "\n    # via fixture\n"


BASE = "pipeshubai/pipeshub-ai-base:runtime@sha256:" + "e" * 64


class Fixture:
    """A small repository that passes every rule; each test breaks one thing."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.write("backend/python/pyproject.toml", PYPROJECT)
        self.write("backend/python/requirements/build.in", "setuptools\n")
        self.write("backend/python/requirements/tools.in", "ruff==0.11.9\n")
        runtime = _pin("requests", "2.34.2", H1) + _pin("litellm", "1.106.2", H2, H3)
        self.locks = {
            "runtime": runtime,
            "dev": runtime + _pin("pytest", "9.1.1", H3),
            "build": _pin("setuptools", "81.0.0", H1),
            "tools": _pin("ruff", "0.11.9", H2),
        }
        self.write_locks()
        self.write("backend/python/requirements/vcs.lock",
                   "etcd3 @ git+https://github.com/kragniz/python-etcd3.git@e58a899579ba416449c4e225b61f039457c8072a\n")
        self.write("contracts/supply-chain/denylist.json", json.dumps(
            {"python": [{"name": "litellm", "versions": ["1.107.0"], "status": "confirmed"}],
             "npm": [{"name": "event-stream", "versions": ["3.3.6"], "status": "confirmed"}]}))
        self.write("contracts/supply-chain/image-pins.json", json.dumps(
            {"tagOnly": [{"ref": "pipeshubai/pipeshub-ai-base:runtime", "category": "first-party", "files": ["Dockerfile"]}]}))
        self.write("Dockerfile", textwrap.dedent("""\
            ARG PY=python:3.12-slim@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f
            FROM ${PY} AS build
            RUN sh requirements/install.sh runtime --project . --editable
            FROM pipeshubai/pipeshub-ai-base:runtime AS web
            RUN npm ci --ignore-scripts
            FROM build
            """))
        self.write(".github/workflows/ci.yml", textwrap.dedent("""\
            jobs:
              test:
                steps:
                  # pip install anything   (a comment is not a command)
                  - run: |
                      backend/python/requirements/install.sh dev --project . --editable
                      pip install --require-hashes --no-deps -r backend/python/requirements/tools.lock
                      npm ci --ignore-scripts
                      uv sync --locked
            """))
        self.write("CONTRIBUTING.md", "Run `npm install` in prose is fine.\n\n```bash\nnpm ci\n```\n")
        self.write("frontend/package.json", json.dumps({"name": "f", "dependencies": {"left-pad": "1.3.0"}}))
        self.lock_json = {"lockfileVersion": 3, "packages": {
            "": {"name": "f"},
            "node_modules/left-pad": {"version": "1.3.0", "resolved": "https://registry.npmjs.org/left-pad/-/left-pad-1.3.0.tgz",
                                      "integrity": "sha512-" + "A" * 86 + "=="}}}
        self.write_node_lock()

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def write_locks(self) -> None:
        inputs = sc.fingerprint(self.root)
        for name, body in self.locks.items():
            self.write(f"backend/python/requirements/{name}.lock", sc._header(name, inputs, "2026-10-26T00:00:00Z") + body)

    def write_node_lock(self) -> None:
        self.write("frontend/package-lock.json", json.dumps(self.lock_json, indent=2))

    def rules(self) -> list[str]:
        return [f.rule for f in sc.run_checks(self.root)]


class SupplyChainCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pxh-sc-")
        self.fx = Fixture(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def assertOnly(self, rule: str) -> list[sc.Finding]:  # noqa: N802 - unittest naming
        findings = sc.run_checks(self.fx.root)
        self.assertTrue(findings, f"expected a {rule} finding")
        self.assertEqual({f.rule for f in findings}, {rule}, "\n".join(map(str, findings)))
        return findings


class TestSecSc07HashedPythonLocks(SupplyChainCase):
    """SEC-SC-07: every Python install is from a lock that pins each package to sha256 hashes."""

    def test_sec_sc_07_the_fixture_passes(self) -> None:
        self.assertEqual(sc.run_checks(self.fx.root), [])

    def test_sec_sc_07_an_entry_without_a_hash_fails(self) -> None:
        self.fx.locks["runtime"] = "requests==2.34.2\n" + _pin("litellm", "1.106.2", H2, H3)
        self.fx.locks["dev"] = self.fx.locks["runtime"] + _pin("pytest", "9.1.1", H3)
        self.fx.write_locks()
        findings = sc.run_checks(self.fx.root)
        # An unhashed line is not a lock entry, so the requirement also reads as unlocked.
        self.assertEqual({f.rule for f in findings}, {"PY-LOCK-HASH", "PY-LOCK-AGREE"})
        self.assertTrue(all("requests" in f.message for f in findings))

    def test_sec_sc_07_a_range_instead_of_a_pin_fails(self) -> None:
        self.fx.locks["build"] = f"setuptools>=81 --hash=sha256:{H1}\n"
        self.fx.write_locks()
        self.assertEqual(set(self.fx.rules()), {"PY-LOCK-HASH", "PY-LOCK-AGREE"})

    def test_sec_sc_07_an_index_option_in_a_lock_fails(self) -> None:
        self.fx.locks["tools"] = "--extra-index-url https://evil.example/simple\n" + self.fx.locks["tools"]
        self.fx.write_locks()
        self.assertOnly("PY-LOCK-INDEX")

    def test_sec_sc_07_a_git_requirement_not_pinned_to_a_commit_fails(self) -> None:
        self.fx.write("backend/python/requirements/vcs.lock", "etcd3 @ git+https://github.com/kragniz/python-etcd3.git@main\n")
        self.assertEqual(set(self.fx.rules()), {"PY-LOCK-VCS", "PY-LOCK-AGREE"})

    def test_sec_sc_07_pip_install_without_hashes_fails_in_a_workflow_and_a_dockerfile(self) -> None:
        self.fx.write(".github/workflows/bad.yml", "jobs:\n  a:\n    steps:\n      - run: pip install uv\n")
        self.fx.write("deploy/Dockerfile", "FROM scratch\nRUN uv pip install --system \\\n    -e .\n")
        findings = self.assertOnly("PY-INSTALL")
        self.assertEqual(sorted(f.path for f in findings), [".github/workflows/bad.yml:4", "deploy/Dockerfile:2"])

    def test_sec_sc_07_a_quoted_or_path_prefixed_pip_without_hashes_fails(self) -> None:
        self.fx.write(".github/workflows/bad.yml", "jobs:\n  a:\n    steps:\n      - run: |\n"
                      '          "$RUNNER_TEMP/venv/bin/pip" install -r backend/db/requirements.txt\n'
                      "          /opt/venv/bin/pip3 install x\n"
                      "          '$VENV/bin/python3.12' -m pip install y\n"
                      '          "$RUNNER_TEMP/venv/bin/pip" install --require-hashes --no-deps -r r.lock\n')
        # A quoted pip is kept only as the command (followed by `install`); a message ending in a pip path stays masked.
        self.fx.write("scripts/setup.sh", '"$VENV/bin/pip" install z\necho "pip install is not run here"\n'
                      '"pip" install w\necho "pip install x with /opt/venv/bin/pip"\n'
                      # A continued quoted pip, and hash text inside a quoted argument (not an option).
                      '"$VENV/bin/pip" \\\n    install q\npip install r "foo/--require-hashes/pip" install\n'
                      # A quoted option is still the option.
                      'pip install "--require-hashes" --no-deps -r r.lock\n')
        # Hashed installs in a quoted run scalar and with a quoted option pass.
        self.fx.write(".github/workflows/good.yml", "jobs:\n  a:\n    steps:\n"
                      "      - run: 'pip install --require-hashes --no-deps -r r.lock'\n"
                      '      - run: pip install "--require-hashes" --no-deps -r r.lock\n'
                      "      - run: pip install --no-deps -r r.lock --require-hashes>install.log\n")
        self.fx.write("Makefile", "deps:\n\t'pip3' install v\n")
        findings = self.assertOnly("PY-INSTALL")
        self.assertEqual(sorted(f.path for f in findings),
                         [".github/workflows/bad.yml:5", ".github/workflows/bad.yml:6", ".github/workflows/bad.yml:7",
                          "Makefile:2", "scripts/setup.sh:1", "scripts/setup.sh:3", "scripts/setup.sh:5",
                          "scripts/setup.sh:7"])

    def test_sec_sc_07_a_uv_lock_file_without_a_hash_fails(self) -> None:
        self.fx.write("integration-tests/uv.lock", textwrap.dedent(f"""\
            version = 1
            [[package]]
            name = "six"
            version = "1.17.0"
            source = {{ registry = "https://pypi.org/simple" }}
            sdist = {{ url = "https://files.example/six-1.17.0.tar.gz", hash = "sha256:{H1}" }}
            wheels = [{{ url = "https://files.example/six-1.17.0-py3-none-any.whl" }}]
            """))
        findings = self.assertOnly("PY-LOCK-HASH")
        self.assertIn("six==1.17.0", findings[0].message)

    def test_sec_sc_07_uv_sync_must_be_locked(self) -> None:
        self.fx.write(".github/workflows/bad.yml", "jobs:\n  a:\n    steps:\n      - run: uv sync\n")
        self.assertOnly("PY-INSTALL")

    def test_sec_sc_07_the_contributing_guide_is_checked_inside_code_blocks_only(self) -> None:
        self.fx.write("CONTRIBUTING.md", "Prose: pip install x.\n\n```bash\npip install uv\n```\n")
        findings = self.assertOnly("PY-INSTALL")
        self.assertEqual(findings[0].path, "CONTRIBUTING.md:4")

    def test_sec_sc_07_a_hash_the_index_does_not_publish_fails_verification(self) -> None:
        published = {H1: "requests-2.34.2-py3-none-any.whl", H2: "litellm-1.106.2-py3-none-any.whl",
                     H3: "pytest-9.1.1-py3-none-any.whl"}
        with mock.patch.object(sc, "published_files", lambda name, version, cache: dict(published)), \
                mock.patch("sys.stdout"):
            self.assertEqual(sc.cmd_verify_hashes(self.fx.root), 0)
        del published[H3]
        with mock.patch.object(sc, "published_files", lambda name, version, cache: dict(published)), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            self.assertEqual(sc.cmd_verify_hashes(self.fx.root), 1)

    def test_sec_sc_07_a_release_with_no_file_for_a_target_platform_fails_verification(self) -> None:
        published = {H1: "requests-2.34.2-cp312-cp312-win_amd64.whl", H2: "litellm-1.106.2-py3-none-any.whl",
                     H3: "pytest-9.1.1-py3-none-any.whl"}
        with mock.patch.object(sc, "published_files", lambda name, version, cache: dict(published)), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            self.assertEqual(sc.cmd_verify_hashes(self.fx.root), 1)

    def test_sec_sc_07_install_sh_refuses_an_unknown_set_and_another_python(self) -> None:
        script = REAL_REPO / "backend/python/requirements/install.sh"
        bad_set = subprocess.run(["sh", str(script), "everything"], capture_output=True, text=True, check=False)
        self.assertEqual(bad_set.returncode, 2)
        fake = Path(self._tmp.name) / "python"
        fake.write_text("#!/bin/sh\nexec %s -c 'import sys; sys.exit(\"the locks are resolved for CPython 3.12; this is pypy\")'\n"
                        % sys.executable)
        fake.chmod(0o755)
        other = subprocess.run(["sh", str(script), "runtime"], capture_output=True, text=True, check=False,
                               env={**os.environ, "PYTHON": str(fake)})
        self.assertNotEqual(other.returncode, 0)
        self.assertIn("CPython 3.12", other.stderr)

    def test_sec_sc_07_install_sh_installs_every_lock_with_require_hashes(self) -> None:
        text = (REAL_REPO / "backend/python/requirements/install.sh").read_text(encoding="utf-8")
        for target in ('"$here/build.lock"', '"$here/$set_name.lock"'):
            line = next(line for line in text.splitlines() if target in line)
            self.assertIn("--require-hashes", line)
        self.assertIn("--no-deps", text)

    def test_sec_sc_07_install_sh_gets_uv_from_its_hashed_entry_and_refuses_what_it_cannot_honour(self) -> None:
        script = REAL_REPO / "backend/python/requirements/install.sh"
        text = script.read_text(encoding="utf-8")
        line = next(line for line in text.splitlines() if '"$uv_dir/uv.lock"' in line and "pip_install" in line)
        self.assertIn("--require-hashes", line)
        self.assertIn("--no-config --no-deps", text)
        entry = re.search(r"^uv==.*\\\n(?:    --hash=sha256:[0-9a-f]{64}(?: \\)?\n)+",
                          (REAL_REPO / "backend/python/requirements/tools.lock").read_text(encoding="utf-8"), re.M)
        self.assertIsNotNone(entry, "tools.lock has no hashed uv entry for install.sh to install")
        fake = Path(self._tmp.name) / "python"
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        for how, args in (("conda", []), ("uv", ["--", "--dry-run"])):
            r = subprocess.run(["sh", str(script), "dev", *args], capture_output=True, text=True, check=False,
                               env={**os.environ, "PYTHON": str(fake), "INSTALL_WITH": how})
            self.assertEqual(r.returncode, 2, r.stderr)

    def _vcs_lock_installs(self, origin: dict | None, *pip_args: str, pip_config: str | None = "") -> int:
        """How often install.sh hands vcs.lock to pip, with etcd3 installed from ``origin`` (None: not installed) and
        ``pip config list`` printing ``pip_config`` (None: it fails)."""
        tmp = Path(tempfile.mkdtemp(dir=self._tmp.name))
        if origin is not None:
            info = tmp / "site/etcd3-0.12.0.dist-info"
            info.mkdir(parents=True)
            (info / "METADATA").write_text("Metadata-Version: 2.1\nName: etcd3\nVersion: 0.12.0\n")
            (info / "direct_url.json").write_text(json.dumps(origin))
        # Records pip's arguments, passes the interpreter check on any version, and runs everything else for real; -S
        # hides this interpreter's own packages, which hold a real etcd3 in CI and in the images.
        (tmp / "pip.conf.txt").write_text(pip_config or "")
        fake = tmp / "python"
        fake.write_text(f"""#!/bin/sh
case "$*" in
  "-m pip config list") cat "{tmp}/pip.conf.txt"; exit {int(pip_config is None)} ;;
  "-m pip "*) echo "$*" >> "{tmp}/pip.log"; exit 0 ;;
  *"the locks are resolved for"*) exit 0 ;;
esac
PYTHONPATH="{tmp}/site" exec "{sys.executable}" -S "$@"
""")
        fake.chmod(0o755)
        r = subprocess.run(["sh", str(REAL_REPO / "backend/python/requirements/install.sh"), "runtime", *pip_args],
                           capture_output=True, text=True, check=False,
                           env={**os.environ, "PYTHON": str(fake), "INSTALL_WITH": "pip"})
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = (tmp / "pip.log").read_text().splitlines()
        self.assertTrue(any("runtime.lock" in c for c in calls), "the hashed lock is always installed")
        return sum("vcs.lock" in c for c in calls)

    def test_sec_sc_07_install_sh_fetches_a_git_requirement_only_when_its_locked_commit_is_not_installed(self) -> None:
        lock = (REAL_REPO / "backend/python/requirements/vcs.lock").read_text(encoding="utf-8")
        url, commit = re.search(r"^etcd3 @ git\+(\S+)@([0-9a-f]{40})", lock, re.M).groups()
        locked = {"url": url, "vcs_info": {"vcs": "git", "commit_id": commit}}
        self.assertEqual(self._vcs_lock_installs(locked), 0, "the base image has it: no route to github.com is needed")
        for why, origin in (("not installed", None),
                            ("another commit", {"url": url, "vcs_info": {"vcs": "git", "commit_id": "0" * 40}}),
                            ("another repository", {**locked, "url": "https://github.com/x/etcd3.git"}),
                            ("a subdirectory of it", {**locked, "subdirectory": "etcd3"}),
                            ("no recorded origin", {})):
            with self.subTest(why):
                self.assertEqual(self._vcs_lock_installs(origin), 1)
        with self.subTest("PIP_ARGS"):
            self.assertEqual(self._vcs_lock_installs(locked, "--", "--dry-run"), 1)
        for config in (":env:.target='/x'", "global.prefix='/x'", "install.user='true'", None):
            with self.subTest(pip_config=config):
                self.assertEqual(self._vcs_lock_installs(locked, pip_config=config), 1, "pip installs somewhere else")
        # The Dockerfile sets this one; it names no destination.
        self.assertEqual(self._vcs_lock_installs(locked, pip_config=":env:.root-user-action='ignore'"), 0)

    def test_sec_sc_07_git_requirements_are_split_out_of_the_resolver_output(self) -> None:
        body, vcs = sc._split_vcs(
            "etcd3 @ git+https://github.com/x/y.git@" + "1" * 40 + " ; sys_platform == 'linux'\n"
            "    # via fixture\n" + _pin("six", "1.17.0", H1))
        self.assertEqual(vcs, ["etcd3 @ git+https://github.com/x/y.git@" + "1" * 40 + " ; sys_platform == 'linux'"])
        self.assertTrue(body.startswith("six==1.17.0"))


class TestSecSc08LockAgreesWithPyproject(SupplyChainCase):
    """SEC-SC-08: a lock older than pyproject.toml, or one that disagrees with it, fails."""

    def test_sec_sc_08_a_changed_pyproject_makes_every_lock_stale(self) -> None:
        self.fx.write("backend/python/pyproject.toml", PYPROJECT.replace('"requests==2.34.2"', '"requests==2.35.0"'))
        rules = self.fx.rules()
        self.assertEqual(rules.count("PY-LOCK-STALE"), 4)
        self.assertIn("PY-LOCK-AGREE", rules)

    def test_sec_sc_08_a_changed_tools_in_makes_the_locks_stale(self) -> None:
        self.fx.write("backend/python/requirements/tools.in", "ruff==0.11.9\nwatchdog\n")
        self.assertEqual(set(self.fx.rules()), {"PY-LOCK-STALE", "PY-LOCK-AGREE"})

    def test_sec_sc_08_a_lock_edited_to_a_version_the_pin_refuses_fails(self) -> None:
        self.fx.locks["runtime"] = _pin("requests", "2.33.0", H1) + _pin("litellm", "1.106.2", H2, H3)
        self.fx.locks["dev"] = self.fx.locks["runtime"] + _pin("pytest", "9.1.1", H3)
        self.fx.write_locks()
        findings = self.assertOnly("PY-LOCK-AGREE")
        self.assertIn("requests==2.33.0 does not satisfy requests==2.34.2", findings[0].message)

    def test_sec_sc_08_a_required_package_missing_from_the_lock_fails(self) -> None:
        self.fx.locks["dev"] = self.fx.locks["runtime"]
        self.fx.write_locks()
        findings = self.assertOnly("PY-LOCK-AGREE")
        self.assertIn("pytest is required but not locked", findings[0].message)

    def test_sec_sc_08_the_project_naming_its_own_extra_needs_what_the_extra_requires(self) -> None:
        own = PYPROJECT.replace('    "requests==2.34.2",\n', '    "fixture[http]",\n').replace(
            'dev = ["pytest"]', 'dev = ["pytest"]\nhttp = ["requests==2.34.2"]')
        self.fx.write("backend/python/pyproject.toml", own)
        self.fx.write_locks()
        self.assertEqual(self.fx.rules(), [])
        self.fx.locks["runtime"] = _pin("litellm", "1.106.2", H2)
        self.fx.locks["dev"] = self.fx.locks["runtime"] + _pin("pytest", "9.1.1", H3)
        self.fx.write_locks()
        findings = self.assertOnly("PY-LOCK-AGREE")
        self.assertIn("requests is required but not locked", findings[0].message)

    def test_sec_sc_08_an_excluded_dependency_in_a_lock_fails(self) -> None:
        self.fx.locks["runtime"] += _pin("cchardet", "2.4.0", H1)
        self.fx.locks["dev"] += _pin("cchardet", "2.4.0", H1)
        self.fx.write_locks()
        self.assertOnly("PY-LOCK-AGREE")

    def test_sec_sc_08_runtime_and_dev_must_lock_the_same_files(self) -> None:
        self.fx.locks["dev"] = _pin("requests", "2.34.2", H3) + _pin("litellm", "1.106.2", H2, H3) + _pin("pytest", "9.1.1", H3)
        self.fx.write_locks()
        self.assertOnly("PY-LOCK-SUBSET")


class TestSecSc09Denylist(SupplyChainCase):
    """SEC-SC-09: no lock resolves to a denylisted release, and no direct requirement admits one."""

    def test_sec_sc_09_a_denylisted_python_release_in_a_lock_fails(self) -> None:
        self.fx.write("backend/python/pyproject.toml", PYPROJECT.replace('"litellm>=1.79.2,<1.107"', '"litellm>=1.79.2"'))
        self.fx.locks["runtime"] = _pin("requests", "2.34.2", H1) + _pin("litellm", "1.107.0", H2)
        self.fx.locks["dev"] = self.fx.locks["runtime"] + _pin("pytest", "9.1.1", H3)
        self.fx.write_locks()
        findings = self.assertOnly("DENYLIST")
        paths = {f.path.split(":")[0] for f in findings}
        self.assertEqual(paths, {"backend/python/requirements/runtime.lock", "backend/python/requirements/dev.lock",
                                 "backend/python/pyproject.toml"})

    def test_sec_sc_09_a_requirement_that_admits_a_denylisted_release_fails(self) -> None:
        self.fx.write("backend/python/pyproject.toml", PYPROJECT.replace('"litellm>=1.79.2,<1.107"', '"litellm>=1.79.2"'))
        self.fx.write_locks()
        findings = self.assertOnly("DENYLIST")
        self.assertIn("admits denylisted litellm 1.107.0", findings[0].message)

    def test_sec_sc_09_a_denylisted_npm_release_fails(self) -> None:
        self.fx.lock_json["packages"]["node_modules/event-stream"] = {
            "version": "3.3.6", "resolved": "https://registry.npmjs.org/event-stream/-/event-stream-3.3.6.tgz",
            "integrity": "sha512-" + "B" * 86 + "=="}
        self.fx.write_node_lock()
        self.assertOnly("DENYLIST")

    def test_sec_sc_09_a_denylisted_release_in_a_uv_lock_fails(self) -> None:
        self.fx.write("integration-tests/uv.lock", 'version = 1\n[[package]]\nname = "litellm"\nversion = "1.107.0"\n')
        self.assertOnly("DENYLIST")

    def test_sec_sc_09_the_uv_projects_requirements_are_checked_too(self) -> None:
        self.fx.write("integration-tests/pyproject.toml", '[project]\nname = "it"\ndependencies = ["litellm>=1.79"]\n')
        findings = self.assertOnly("DENYLIST")
        self.assertEqual(findings[0].path, "integration-tests/pyproject.toml")

    def test_sec_sc_09_the_incident_release_is_on_the_denylist(self) -> None:
        self.assertIn("1.107.0", sc.load_denylist(REAL_REPO)["python"]["litellm"])

    def test_r15_sc_1_an_entry_must_say_whether_its_report_is_confirmed(self) -> None:
        # R15-SC-1: an entry without a status (or an unknown one) cannot tell a reader which reports still need
        # checking; the check names it.
        for status in (None, "maybe"):
            item = {"name": "litellm", "versions": ["1.107.0"]} | ({} if status is None else {"status": status})
            self.fx.write("contracts/supply-chain/denylist.json", json.dumps({"python": [item], "npm": []}))
            findings = self.assertOnly("DENYLIST")
            self.assertIn("status", findings[0].message)

    def test_r15_sc_2_a_release_to_verify_is_denied_as_a_confirmed_one_is(self) -> None:
        # R15-SC-2: "verify" marks a public report PipesHub has not confirmed; the release is still refused.
        self.fx.write("contracts/supply-chain/denylist.json", json.dumps(
            {"python": [{"name": "litellm", "versions": ["1.106.2"], "status": "verify"}], "npm": []}))
        findings = self.assertOnly("DENYLIST")
        self.assertIn("litellm==1.106.2 is denylisted", "\n".join(f.message for f in findings))

    def test_r15_sc_3_the_unconfirmed_litellm_releases_stay_denied_and_marked_verify(self) -> None:
        data = json.loads((REAL_REPO / sc.DENYLIST).read_text(encoding="utf-8"))
        status = {(i["name"], v): i.get("status") for i in data["python"] for v in i["versions"]}
        self.assertEqual(status[("litellm", "1.107.0")], "confirmed")
        self.assertEqual(status[("litellm", "1.82.7")], "verify")
        self.assertEqual(status[("litellm", "1.82.8")], "verify")


class TestSecSc10NodeInstalls(SupplyChainCase):
    """SEC-SC-10: Node installs are `npm ci` against a lock with an integrity hash for every package."""

    def test_sec_sc_10_npm_install_fails_in_a_dockerfile_a_workflow_and_the_guide(self) -> None:
        self.fx.write("web/Dockerfile", "FROM scratch\nRUN npm install -g pm2\n")
        self.fx.write(".github/workflows/web.yml", "jobs:\n  a:\n    steps:\n      - run: |\n          cd frontend\n          npm install\n")
        self.fx.write("CONTRIBUTING.md", "```bash\nnpm i\n```\n")
        findings = self.assertOnly("NODE-CI")
        self.assertEqual(sorted(f.path for f in findings),
                         [".github/workflows/web.yml:6", "CONTRIBUTING.md:2", "web/Dockerfile:2"])

    def test_sec_sc_10_npm_ci_and_npm_uninstall_pass(self) -> None:
        self.fx.write("web/Dockerfile", "FROM scratch\nRUN npm ci --omit=dev --ignore-scripts && npm uninstall x && npm run build\n")
        self.assertEqual(self.fx.rules(), [])

    def test_sec_sc_10_an_install_that_only_writes_the_lock_passes(self) -> None:
        self.fx.write("scripts/vendor.sh", (
            'cd web && npm install --package-lock-only --ignore-scripts "file:x.tgz"\n'
            "npm install --package-lock-only --ignore-scripts=false --ignore-scripts\n"
            "npm install --no-ignore-scripts --package-lock-only --ignore-scripts\n"
        ))
        self.assertEqual(self.fx.rules(), [])

    def test_sec_sc_10_a_lock_only_install_that_may_run_scripts_or_installs_fails(self) -> None:
        self.fx.write("scripts/vendor.sh", (
            "npm install --package-lock-only\n"
            "npm install --package-lock-only=false --ignore-scripts\n"
            "npm install --package-lock-only-ish --ignore-scripts\n"
            "npm install --package-lock-only --ignore-scripts=false\n"
            "npm install --package-lock-only --ignore-scripts --ignore-scripts=false\n"
            "npm install --package-lock-only --ignore-scripts --package-lock-only=false\n"
            "npm install --package-lock-only --ignore-scripts --no-ignore-scripts\n"
            "npm install --package-lock-only --ignore-scripts --no-package-lock-only\n"
            "yarn install --package-lock-only --ignore-scripts\n"
        ))
        findings = self.assertOnly("NODE-CI")
        self.assertEqual(sorted(f.path for f in findings), [f"scripts/vendor.sh:{n}" for n in range(1, 10)])

    def test_sec_sc_10_a_lock_entry_without_integrity_fails(self) -> None:
        del self.fx.lock_json["packages"]["node_modules/left-pad"]["integrity"]
        self.fx.write_node_lock()
        findings = self.assertOnly("NODE-INTEGRITY")
        self.assertIn("node_modules/left-pad has no sha512 integrity", findings[0].message)

    def test_sec_sc_10_a_lock_entry_resolved_off_the_registry_fails(self) -> None:
        self.fx.lock_json["packages"]["node_modules/left-pad"]["resolved"] = "https://evil.example/left-pad.tgz"
        self.fx.write_node_lock()
        self.assertOnly("NODE-INTEGRITY")

    def _vendor(self, resolved: str, data: bytes = b"tarball bytes", integrity: str | None = None) -> None:
        self.fx.write("frontend/vendor/pad-1.0.0.tgz", "")
        (self.fx.root / "frontend/vendor/pad-1.0.0.tgz").write_bytes(data)
        digest = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
        self.fx.lock_json["packages"]["node_modules/pad"] = {"version": "1.0.0", "resolved": resolved,
                                                            "integrity": digest if integrity is None else integrity}
        self.fx.write_node_lock()

    def test_sec_sc_10_a_vendored_tarball_inside_the_repository_with_its_hash_passes(self) -> None:
        self._vendor("file:vendor/pad-1.0.0.tgz")
        self.assertEqual(sc.run_checks(self.fx.root), [])

    def test_sec_sc_10_a_vendored_tarball_is_refused_unless_it_is_in_the_repository_and_matches(self) -> None:
        other = "sha512-" + base64.b64encode(hashlib.sha512(b"other bytes").digest()).decode()
        cases = {
            "is not exactly the sha512 of the file": ("file:vendor/pad-1.0.0.tgz", other),
            "is not a vendored tarball in the repository": ("file:vendor/missing-1.0.0.tgz", None),
            "is not a path inside the repository": ("file:../outside/pad-1.0.0.tgz", None),
            "is not a path inside the repository ": ("file:/tmp/pad-1.0.0.tgz", None),
            "has no sha512 integrity": ("file:vendor/pad-1.0.0.tgz", ""),
            "resolves outside the npm registry": ("git+https://example.com/pad.git#0123", None),
        }
        for why, (resolved, integrity) in cases.items():
            with self.subTest(resolved=resolved, integrity=integrity):
                self._vendor(resolved, integrity=integrity)
                (finding,) = self.assertOnly("NODE-INTEGRITY")
                self.assertIn(why.strip(), finding.message)

    def test_sec_sc_10_a_target_npm_resolves_elsewhere_is_refused_even_with_a_matching_decoy(self) -> None:
        """npm-package-arg reads a file: target as a URL: a leading ~ is the home directory, and `.`, `..`,
        percent escapes, backslashes, `?` and `#` change the path. A decoy committed at the literal path must not pass."""
        decoy = b"decoy bytes"
        both = " ".join("sha512-" + base64.b64encode(hashlib.sha512(b).digest()).decode() for b in (decoy, b"home bytes"))
        for target in ("~/.npm/pad.tgz", "~", "vendor/./pad.tgz", "vendor/%70ad.tgz", "vendor\\pad.tgz",
                       "vendor/pad.tgz#x", "vendor/pad.tgz?x", "C:/pad.tgz"):
            with self.subTest(target=target):
                literal = self.fx.root / "frontend" / target
                if literal.parent.is_relative_to(self.fx.root):
                    literal.parent.mkdir(parents=True, exist_ok=True)
                    if not literal.is_dir():
                        literal.write_bytes(decoy)
                self.fx.lock_json["packages"]["node_modules/pad"] = {"version": "1.0.0", "resolved": f"file:{target}",
                                                                    "integrity": both}
                self.fx.write_node_lock()
                (finding,) = self.assertOnly("NODE-INTEGRITY")
                self.assertIn("is not a path inside the repository", finding.message)

    def test_sec_sc_10_a_vendored_tarball_needs_exactly_its_own_hash(self) -> None:
        """npm accepts a file matching any listed hash, so a second token would let another file through."""
        own = "sha512-" + base64.b64encode(hashlib.sha512(b"tarball bytes").digest()).decode()
        other = "sha512-" + base64.b64encode(hashlib.sha512(b"other bytes").digest()).decode()
        for integrity in (f"{own} {other}", f"{other} {own}", f"{own}?opt"):
            with self.subTest(integrity=integrity):
                self._vendor("file:vendor/pad-1.0.0.tgz", integrity=integrity)
                (finding,) = self.assertOnly("NODE-INTEGRITY")
                self.assertIn("is not exactly the sha512 of the file", finding.message)

    def test_sec_sc_10_a_package_json_with_dependencies_and_no_lock_fails(self) -> None:
        self.fx.write("tools/x/package.json", json.dumps({"dependencies": {"left-pad": "1.3.0"}}))
        self.assertOnly("NODE-INTEGRITY")

    def test_sec_sc_10_a_version_1_lock_fails(self) -> None:
        self.fx.lock_json["lockfileVersion"] = 1
        self.fx.write_node_lock()
        self.assertOnly("NODE-INTEGRITY")


class TestSecSc07InstallsOutsideImagesAndCi(SupplyChainCase):
    """C6.44: every file that runs or tells someone to run an install is held to the lock rules, not only images and
    CI: the shell scripts and Makefiles a person or a job runs, the translated contributor guides, package.json
    scripts; an environment resolved at run time (`uv run --with`, uvx, pipx) and an npx that would fetch a package no
    lock holds fail too. What may stay unlocked is listed with its reason in unlocked-installs.json."""

    def _with_bin(self) -> None:
        self.fx.lock_json["packages"]["node_modules/left-pad"]["bin"] = {"left-pad": "cli.js"}
        self.fx.write_node_lock()

    def test_c644_1_a_shell_script_and_a_makefile_install_fail_but_a_message_naming_one_does_not(self) -> None:
        self.fx.write("scripts/setup.sh", 'echo "run pip install x yourself"\npip install requests\n')
        self.fx.write("scripts/Makefile", 'setup:\n\t@echo "uv pip install is gone"\n\tcd py && uv pip install -e .\n')
        findings = self.assertOnly("PY-INSTALL")
        self.assertEqual(sorted(f.path for f in findings), ["scripts/Makefile:3", "scripts/setup.sh:2"])

    def test_c644_2_a_translated_contributor_guide_is_checked_in_its_code_blocks(self) -> None:
        self.fx.write("docs/i18n/de/CONTRIBUTING.md", "Führe `npm install` aus.\n\n```bash\nnpm install\n```\n")
        self.assertEqual([f.path for f in self.assertOnly("NODE-CI")], ["docs/i18n/de/CONTRIBUTING.md:4"])

    def test_c644_3_an_environment_resolved_at_run_time_fails(self) -> None:
        for command in ("uv run --no-project --with requests python x.py", "uvx ruff check", "pipx install poetry",
                        "uv tool install omnigent"):
            with self.subTest(command=command):
                self.fx.write(".github/workflows/adhoc.yml", f"jobs:\n  a:\n    steps:\n      - run: {command}\n")
                self.assertOnly("PY-INSTALL")
        self.fx.write(".github/workflows/adhoc.yml", "jobs:\n  a:\n    steps:\n      - run: uv run --locked pytest\n")
        self.assertEqual(self.fx.rules(), [])

    def test_c644_4_npx_runs_only_what_a_committed_lock_installs(self) -> None:
        self._with_bin()
        self.fx.write(".github/workflows/npx.yml", "jobs:\n  a:\n    steps:\n      - run: npx --no-install left-pad x\n")
        self.assertEqual(self.fx.rules(), [])
        for command in ("npx open-cli report.html", "npx left-pad@1.3.0 x", "npx -p evil-pkg left-pad", "npx --package=evil left-pad"):
            with self.subTest(command=command):
                self.fx.write(".github/workflows/npx.yml", f"jobs:\n  a:\n    steps:\n      - run: {command}\n")
                self.assertOnly("NODE-NPX")

    def test_c644_5_a_package_json_script_is_checked_too(self) -> None:
        self._with_bin()
        self.fx.write("frontend/package.json", json.dumps(
            {"name": "f", "dependencies": {"left-pad": "1.3.0"}, "scripts": {"a": "npx left-pad", "b": "npx open-cli r.html"}}))
        (finding,) = self.assertOnly("NODE-NPX")
        self.assertIn("open-cli", finding.message)

    def test_c644_6_a_listed_unlocked_install_passes_and_an_entry_that_excuses_nothing_fails(self) -> None:
        self.fx.write("tests/sdk.sh", "pip install -e . pytest\n")
        entry = {"rule": "PY-INSTALL", "file": "tests/sdk.sh", "match": "pip install -e .", "reason": "an SDK as users install it"}
        self.fx.write("contracts/supply-chain/unlocked-installs.json", json.dumps({"installs": [entry]}))
        self.assertEqual(self.fx.rules(), [])
        self.fx.write("contracts/supply-chain/unlocked-installs.json", json.dumps({"installs": [{**entry, "rule": "NODE-NPX"}]}))
        self.assertEqual(sorted(self.fx.rules()), ["NODE-NPX", "PY-INSTALL"], "an entry excuses its own rule only")
        self.fx.write("tests/sdk.sh", "echo done\n")
        self.fx.write("contracts/supply-chain/unlocked-installs.json", json.dumps({"installs": [entry]}))
        (stale,) = self.assertOnly("PY-INSTALL")
        self.assertIn("drop the entry", stale.message)

    def test_c644_6b_a_build_lists_its_own_unlocked_installs_beside_the_shared_list(self) -> None:
        """A build that adds files of its own lists their excuses under contracts/supply-chain/extra/, merged into
        the shared list and held to the same rules."""
        self.fx.write("tests/sdk.sh", "pip install -e . pytest\n")
        entry = {"rule": "PY-INSTALL", "file": "tests/sdk.sh", "match": "pip install -e .", "reason": "an SDK as users install it"}
        self.fx.write("contracts/supply-chain/extra/unlocked-installs.json", json.dumps({"installs": [entry]}))
        self.assertEqual(self.fx.rules(), [])
        self.fx.write("tests/sdk.sh", "echo done\n")
        (stale,) = self.assertOnly("PY-INSTALL")
        self.assertIn("drop the entry", stale.message)


class TestSdkJobLocks(SupplyChainCase):
    """C644-FU-3: the SDK job's provisioning helpers and the Python SDK suite's test tools install from hashed locks
    (integration-tests/sdk_tests/requirements/); only the SDK under test installs from its own pyproject."""

    SDK_DIR = REAL_REPO / "integration-tests" / "sdk_tests"
    WORKFLOW = REAL_REPO / ".github" / "workflows" / "sdk-tests.yml"

    def _lines(self, path: Path) -> list[str]:
        return [line for _, line in sc._command_lines(path)]

    def test_c644_7_the_sdk_jobs_helpers_run_from_the_hashed_helpers_lock(self) -> None:
        lines = self._lines(self.WORKFLOW)
        self.assertFalse([ln for ln in lines if sc._PY_ADHOC.search(ln)], "no environment resolved at run time")
        (install,) = [ln for ln in lines if sc._PIP_INSTALL.search(ln)]
        for flag in ("--require-hashes", "--no-deps", "-r integration-tests/sdk_tests/requirements/helpers.lock"):
            self.assertIn(flag, install)
        helpers = [ln for ln in lines if re.search(r"(provision_sdk_test_env|with_oauth_app)\.py", ln)]
        self.assertEqual(len(helpers), 3, helpers)
        for ln in helpers:
            self.assertTrue(ln.startswith('"$SDK_HELPERS_PYTHON" '), ln)

    def test_c644_8_the_python_suites_test_tools_come_from_the_hashed_tests_lock_before_the_sdk(self) -> None:
        script = self.SDK_DIR / "run_sdk_tests.sh"
        installs = [ln for ln in self._lines(script) if sc._PIP_INSTALL.search(ln)]
        self.assertEqual(len(installs), 2, installs)
        tools, sdk = installs
        for flag in ("--require-hashes", "--no-deps", '-r ""'):
            self.assertIn(flag, tools)
        self.assertIn('TEST_TOOLS_LOCK=$(realpath "$(dirname "$0")/requirements/tests.lock")', script.read_text())
        self.assertNotIn("--require-hashes", sdk)
        self.assertNotRegex(sdk, r"\bpytest", "a test tool installed beside the SDK would resolve unlocked")
        locked = {sc.canonicalize_name(line) for line in sc._in_lines(self.SDK_DIR / "requirements" / "tests.in")}
        # The suite's own command line needs these plugins: -n (xdist), --timeout, and the async tests.
        self.assertLessEqual({"pytest", "pytest-xdist", "pytest-timeout", "pytest-asyncio"}, locked)

    def test_c644_9_the_excuse_list_holds_only_the_sdk_under_test(self) -> None:
        text = (REAL_REPO / sc.UNLOCKED_INSTALLS).read_text(encoding="utf-8")
        self.assertNotIn("C644-FU-3", text)
        entries = [e for e in json.loads(text)["installs"] if e["file"].startswith(("integration-tests/sdk_tests/", ".github/workflows/sdk-tests"))]
        self.assertEqual([e["file"] for e in entries], ["integration-tests/sdk_tests/run_sdk_tests.sh"])
        matched = [ln for ln in self._lines(self.SDK_DIR / "run_sdk_tests.sh") if entries[0]["match"] in ln]
        self.assertEqual(len(matched), 1, matched)
        self.assertIn("--editable", matched[0])

    def test_c644_10_the_helpers_lock_holds_every_package_the_helpers_import(self) -> None:
        import ast

        locks, _ = sc.load_locks(REAL_REPO)
        self.assertLessEqual({"sdk-helpers", "sdk-tests"}, set(locks))
        helper_dir = REAL_REPO / "integration-tests" / "helper"
        todo = [self.SDK_DIR / "provision_sdk_test_env.py", self.SDK_DIR / "with_oauth_app.py"]
        seen: set[Path] = set()
        third_party: set[str] = set()
        while todo:
            path = todo.pop()
            if path in seen:
                continue
            seen.add(path)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                    [node.module] if isinstance(node, ast.ImportFrom) and node.module and not node.level else [])
                for name in names:
                    parts = name.split(".")
                    top = parts[0]
                    # pipeshub_client falls back to `from helper.local_auth import ...`.
                    local = helper_dir / f"{parts[1] if top == 'helper' and len(parts) > 1 else top}.py"
                    if local.exists():
                        todo.append(local)
                    elif top not in sys.stdlib_module_names and top not in ("helper", "__future__"):
                        third_party.add(sc.canonicalize_name(top))
        self.assertIn("pydantic", third_party, "the walk reaches local_auth")
        locked = {e.key for e in locks["sdk-helpers"].entries}
        self.assertLessEqual(third_party, locked)
        self.assertLessEqual(third_party, {sc.canonicalize_name(n) for n in sc._in_lines(self.SDK_DIR / "requirements" / "helpers.in")})

    def test_c644_11_a_standalone_lock_is_held_to_the_lock_rules(self) -> None:
        spec = sc.STANDALONE_LOCKS["sdk-tests"]
        self.fx.write(str(spec.source), "pytest\n")
        (missing,) = self.assertOnly("PY-LOCK-MISSING")
        self.assertEqual(missing.path, str(spec.lock))
        header = sc._header("sdk-tests", sc.standalone_fingerprint(self.fx.root, "sdk-tests"), "2026-11-05T00:00:00Z")
        self.fx.write(str(spec.lock), header + _pin("pytest", "9.2.0", H1))
        self.assertEqual(self.fx.rules(), [])
        self.assertIn(f"-r {spec.lock}", header)
        self.fx.write(str(spec.lock), header + "pytest==9.2.0\n")
        self.assertEqual(sorted(set(self.fx.rules())), ["PY-LOCK-AGREE", "PY-LOCK-HASH"], "unhashed, so not locked")
        self.fx.write(str(spec.source), "pytest\npytest-xdist\n")
        self.fx.write(str(spec.lock), header + _pin("pytest", "9.2.0", H1))
        self.assertEqual(sorted(set(self.fx.rules())), ["PY-LOCK-AGREE", "PY-LOCK-STALE"])

    def test_c644_12_lock_check_resolves_each_set_against_its_own_recorded_cutoff(self) -> None:
        # The SDK locks were written alone (--set) a week after the backend's; one shared cutoff would re-resolve
        # them against the backend's date and report them stale every week.
        spec = sc.STANDALONE_LOCKS["sdk-tests"]
        self.fx.write(str(spec.source), "pytest\n")
        self.fx.write(str(spec.lock), sc._header("sdk-tests", sc.standalone_fingerprint(self.fx.root, "sdk-tests"),
                                                  "2026-11-05T00:00:00Z") + _pin("pytest", "9.2.0", H1))
        seen: dict[str, str] = {}

        def backend(repo: Path, out_dir: Path, uv: str, cutoff: str, *_: object) -> None:
            seen["backend"] = cutoff
            for n in (*sc.HASHED_LOCKS, "vcs"):
                (out_dir / "requirements" / f"{n}.lock").write_text((repo / sc.REQ_DIR / f"{n}.lock").read_text())

        def standalone(repo: Path, name: str, out_dir: Path, uv: str, cutoff: str, *_: object) -> None:
            seen[name] = cutoff
            (out_dir / "requirements.lock").write_text((repo / sc.STANDALONE_LOCKS[name].lock).read_text())

        with mock.patch.dict(os.environ, {"UV": "/bin/true"}), mock.patch.object(sc, "generate_locks", backend), \
                mock.patch.object(sc, "generate_standalone_lock", standalone):
            self.assertEqual(sc.cmd_lock(self.fx.root, True, []), 0)
        self.assertEqual(seen, {"backend": "2026-10-26T00:00:00Z", "sdk-tests": "2026-11-05T00:00:00Z"})


class TestSecSc08NoInstallScripts(SupplyChainCase):
    """SEC-SC-08 (C6.44): an image build runs no npm install script but those install-scripts.json names."""

    def scripted(self, name: str = "esbuild") -> None:
        self.fx.lock_json["packages"][f"node_modules/{name}"] = {
            "version": "1.0.0", "resolved": f"https://registry.npmjs.org/{name}/-/{name}-1.0.0.tgz",
            "integrity": "sha512-" + "B" * 86 + "==", "hasInstallScript": True}
        self.fx.write_node_lock()

    def contract(self, packages: dict, scripted_installs: list | None = None) -> None:
        self.fx.write("contracts/supply-chain/install-scripts.json", json.dumps(
            {"packages": packages, "scriptedInstalls": scripted_installs or []}))

    def test_sec_sc_08_a_dockerfile_npm_ci_with_scripts_fails(self) -> None:
        self.fx.write("web/Dockerfile", f"FROM {BASE}\nRUN npm ci --omit=dev && npm cache clean --force\n")
        findings = self.assertOnly("NODE-SCRIPTS")
        self.assertIn("web/Dockerfile:2", findings[0].path)

    def test_sec_sc_08_a_listed_scripted_install_passes_and_only_that_command(self) -> None:
        self.fx.write("web/Dockerfile", f"FROM {BASE}\nRUN npm ci\nRUN npm ci --omit=dev\n")
        self.contract({}, [{"file": "web/Dockerfile", "command": "npm ci", "why": "test"}])
        findings = self.assertOnly("NODE-SCRIPTS")
        self.assertEqual([f.path for f in findings], ["web/Dockerfile:3"])

    def test_sec_sc_08_a_builds_extra_file_classifies_its_own_scripts_and_installs(self) -> None:
        self.scripted()
        self.fx.write("web/Dockerfile", f"FROM {BASE}\nRUN npm ci\n")
        self.assertEqual({f.path.split(":")[0] for f in self.assertOnly("NODE-SCRIPTS")},
                         {"frontend/package-lock.json", "web/Dockerfile"})
        self.fx.write("contracts/supply-chain/extra/install-scripts.json", json.dumps({
            "packages": {"frontend/package-lock.json": {"esbuild": {"run": "skip", "why": "prebuilt"}}},
            "scriptedInstalls": [{"file": "web/Dockerfile", "command": "npm ci", "why": "test"}]}))
        self.assertEqual(sc.run_checks(self.fx.root), [])
        # An extra entry for a script that is gone leaves the list like a shared one.
        self.fx.write("contracts/supply-chain/extra/install-scripts.json", json.dumps({
            "packages": {"frontend/package-lock.json": {"gone": {"run": "skip", "why": "x"}}}}))
        stale = [f for f in sc.run_checks(self.fx.root) if "gone has no install script now" in f.message]
        # The stale entry is reported against the file that holds it, not the shared contract.
        self.assertEqual([f.path for f in stale], ["contracts/supply-chain/extra/install-scripts.json"])

    def test_sec_sc_08_a_new_package_with_an_install_script_must_be_classified(self) -> None:
        self.scripted()
        self.assertIn("esbuild has an install script", self.assertOnly("NODE-SCRIPTS")[0].message)
        self.contract({"frontend/package-lock.json": {"esbuild": {"run": "skip", "why": "prebuilt"}}})
        self.assertEqual(sc.run_checks(self.fx.root), [])

    def test_sec_sc_08_a_classified_package_whose_script_is_gone_leaves_the_list(self) -> None:
        self.contract({"frontend/package-lock.json": {"esbuild": {"run": "skip", "why": "prebuilt"}}})
        self.assertIn("drop it", self.assertOnly("NODE-SCRIPTS")[0].message)

    def test_sec_sc_08_a_ci_job_npm_ci_with_scripts_fails_in_either_run_form(self) -> None:
        # C644-FU-2: a CI job's secrets and token are in the environment a lifecycle script inherits.
        self.fx.write(".github/workflows/w.yml", textwrap.dedent("""\
            jobs:
              j:
                steps:
                  - run: npm ci
                  - name: both
                    run: |
                      (cd backend && npm ci --no-audit)
                      (cd frontend && npm ci --ignore-scripts)
                  # npm ci in a comment is no step
            """))
        self.assertEqual([f.path for f in self.assertOnly("NODE-SCRIPTS")],
                         [".github/workflows/w.yml:4", ".github/workflows/w.yml:7"])
        self.fx.write(".github/workflows/w.yml", "jobs:\n  j:\n    steps:\n      - run: npm ci --ignore-scripts\n")
        self.assertEqual(sc.run_checks(self.fx.root), [])

    def test_sec_sc_08_a_ci_job_may_rebuild_only_a_rebuild_entry(self) -> None:
        self.scripted()
        self.contract({"frontend/package-lock.json": {"esbuild": {"run": "skip", "why": "prebuilt"}}})
        self.fx.write(".github/workflows/w.yml",
                      "jobs:\n  j:\n    steps:\n      - run: npm ci --ignore-scripts && npm rebuild esbuild\n")
        self.assertIn("npm rebuild esbuild", self.assertOnly("NODE-SCRIPTS")[0].message)

    def test_sec_sc_08_every_npm_ci_step_of_this_repository_skips_scripts_by_its_parsed_yaml(self) -> None:
        # The rule reads lines; this reads each workflow as YAML, so a step the line reader misses still fails here.
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML is not installed")
        steps = 0
        for path in sorted((REAL_REPO / ".github" / "workflows").glob("*.y*ml")):
            jobs = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("jobs") or {}
            for name, job in jobs.items():
                for step in job.get("steps") or []:
                    for cmd in re.split(r"&&|\|\||;|\n", str(step.get("run") or "")):
                        if re.search(r"\bnpm\s+ci\b", cmd) and not cmd.strip().startswith("#"):
                            steps += 1
                            self.assertIn("--ignore-scripts", cmd, f"{path.name} {name}: {cmd.strip()}")
        self.assertGreater(steps, 0)

    def test_sec_sc_08_only_a_rebuild_entry_may_run_its_script(self) -> None:
        self.scripted()
        self.fx.write("web/Dockerfile", f"FROM {BASE}\nRUN npm ci --ignore-scripts && npm rebuild esbuild\n")
        self.contract({"frontend/package-lock.json": {"esbuild": {"run": "skip", "why": "prebuilt"}}})
        self.assertIn("npm rebuild esbuild", self.assertOnly("NODE-SCRIPTS")[0].message)
        self.contract({"frontend/package-lock.json": {"esbuild": {"run": "rebuild", "why": "links its binary"}}})
        self.assertEqual(sc.run_checks(self.fx.root), [])


class TestSecSc11ImagePins(SupplyChainCase):
    """SEC-SC-11: a base or service image is pinned by digest, or listed in the report for review."""

    def test_sec_sc_11_a_new_tag_only_base_image_fails(self) -> None:
        self.fx.write("svc/Dockerfile", "FROM debian:bookworm-slim\n")
        findings = self.assertOnly("IMAGE-PIN")
        self.assertIn("debian:bookworm-slim is pinned by tag only", findings[0].message)

    def test_sec_sc_11_a_compose_image_through_a_default_is_resolved(self) -> None:
        # A variable with no default is filled in where the file is deployed: its reference is kept as written.
        self.fx.write("deploy/docker-compose.yml", "services:\n  db:\n    image: mongo:${MONGO_TAG:-8.0.17}\n"
                      "  app:\n    image: ${APP_IMAGE:?}\n  web:\n    image: ${WEB_IMAGE}\n"
                      "  cache:\n    image: redis@sha256:" + "0" * 64 + "${SUFFIX:+-x}\n")
        findings = self.assertOnly("IMAGE-PIN")
        self.assertEqual([f.message.split(" ")[0] for f in findings],
                         ["${APP_IMAGE:?}", "${WEB_IMAGE}", "mongo:8.0.17", "redis@sha256:" + "0" * 64 + "${SUFFIX:+-x}"])

    def test_sec_sc_11_a_listed_image_that_is_now_pinned_must_leave_the_list(self) -> None:
        self.fx.write("Dockerfile", "FROM pipeshubai/pipeshub-ai-base:runtime@sha256:" + "d" * 64 + "\nRUN npm ci --ignore-scripts\n")
        findings = self.assertOnly("IMAGE-PIN")
        self.assertIn("drop the entry", findings[0].message)

    def test_sec_sc_11_only_a_first_party_image_may_stay_listed_by_tag(self) -> None:
        """C6.44: every third-party image is pinned by digest; only an image PipesHub
        builds itself waits, for the release pipeline's signed digest."""
        self.fx.write("svc/Dockerfile", "FROM debian:bookworm-slim\n")
        pins = json.loads((self.fx.root / "contracts/supply-chain/image-pins.json").read_text(encoding="utf-8"))
        pins["tagOnly"].append({"ref": "debian:bookworm-slim", "category": "build-base", "files": ["svc/Dockerfile"]})
        self.fx.write("contracts/supply-chain/image-pins.json", json.dumps(pins))
        findings = self.assertOnly("IMAGE-PIN")
        self.assertIn("debian:bookworm-slim is third-party", findings[0].message)

    def test_sec_sc_11_a_user_run_store_stays_by_tag_only_in_the_files_install_sh_runs(self) -> None:
        self.fx.write("deploy/docker-compose.yml", "services:\n  db:\n    image: mongo:8.0.17\n")
        path = self.fx.root / "contracts/supply-chain/image-pins.json"
        pins = json.loads(path.read_text(encoding="utf-8"))
        pins["userRunFiles"] = ["deploy/docker-compose.yml"]
        pins["tagOnly"].append({"ref": "mongo:8.0.17", "category": "user-run-service", "files": ["deploy/docker-compose.yml"]})
        path.write_text(json.dumps(pins), encoding="utf-8")
        self.assertEqual(sc.run_checks(self.fx.root), [])
        self.fx.write("tests/docker-compose.yml", "services:\n  db:\n    image: mongo:8.0.17\n")
        pins["tagOnly"][-1]["files"].append("tests/docker-compose.yml")
        path.write_text(json.dumps(pins), encoding="utf-8")
        self.assertIn("outside the files install.sh runs", self.assertOnly("IMAGE-PIN")[0].message)

    def test_sec_sc_11_a_build_lists_its_own_tag_only_images_beside_the_shared_list(self) -> None:
        self.fx.write("svc/Dockerfile", "FROM debian:bookworm-slim\n")
        extra = {"tagOnly": [{"ref": "debian:bookworm-slim", "category": "build-base", "files": ["svc/Dockerfile"]}]}
        self.fx.write("contracts/supply-chain/extra/image-pins.json", json.dumps(extra))
        self.assertIn("debian:bookworm-slim is third-party", self.assertOnly("IMAGE-PIN")[0].message,
                      "an extra entry is held to the shared rules")

    def test_sec_sc_11_stage_names_and_scratch_are_not_images(self) -> None:
        refs = sc.image_refs(self.fx.root)
        self.assertNotIn("build", refs)
        self.assertIn("pipeshubai/pipeshub-ai-base:runtime", refs)


    def test_sec_sc_11_an_image_reference_is_reported_even_when_it_is_not_worked_out(self) -> None:
        digest = "@sha256:" + "0" * 64
        cases = {
            # A build argument fills it in.
            "ARG BASE\nFROM ${BASE}\n": "${BASE}",
            # BuildKit gives FROM only the ARGs before the first FROM.
            f"FROM debian:12{digest} AS a\nARG D={digest}\nFROM debian:12${{D}}\n": "debian:12",
            # The builder's platform is not known here.
            f"FROM debian:12{digest}${{TARGETARCH:+-arm}}\n": f"debian:12{digest}${{TARGETARCH:+-arm}}",
            "FROM \\\n  debian:12\n": "debian:12",
            # BuildKit pulls and runs the frontend a syntax directive names, and the image a RUN mount reads from.
            f"# syntax=docker/dockerfile:1\nFROM debian:12{digest}\n": "docker/dockerfile:1",
            f"FROM debian:12{digest}\nRUN --mount=type=bind,from=busybox:1,target=/b true\n": "busybox:1",
            f'FROM debian:12{digest}\nRUN --mount="type=bind,target=/b,from=busybox:1" true\n': "busybox:1",
            f"FROM debian:12{digest}\nCOPY --from=busybox:1 / /\n": "busybox:1",
            "# escape=x\nFROM debian:12\n": "(a Dockerfile this does not read: invalid escape token 'x')",
        }
        for text, ref in cases.items():
            with self.subTest(text=text):
                self.fx.write("svc/Dockerfile", text)
                self.assertIn(ref, sc.image_refs(self.fx.root))
        # A stage, by name in any case or by index, is not an image.
        self.fx.write("svc/Dockerfile", f"FROM debian:12{digest} AS b\nRUN --mount=type=bind,from=B,target=/b true\n"
                      "COPY --from=0 / /\nCOPY --from=B / /\nFROM b\n")
        self.assertEqual({ref for ref in sc.image_refs(self.fx.root) if "@sha256:" not in ref or "$" in ref},
                         {"pipeshubai/pipeshub-ai-base:runtime"})

    def test_sec_sc_11_a_syntax_directive_names_the_frontend_buildkit_forwards_to(self) -> None:
        # parser.DetectSyntax, as builder/build.go forwards it: one leading #! line skipped, # or // as the prefix,
        # the value cut at the first space.
        digest = "@sha256:" + "0" * 64
        base = f"FROM debian:12{digest}\n"
        for text in (f"# syntax=docker/dockerfile:1 {digest}\n", "#!/usr/bin/env docker\n# syntax=docker/dockerfile:1\n",
                     "// syntax=docker/dockerfile:1\n", "#SYNTAX = docker/dockerfile:1\n", "\ufeff# syntax=docker/dockerfile:1\n",
                     "# escape=`\n#  syntax  =docker/dockerfile:1\n", "# syntax=docker/dockerfile:1\n# escape=x\n",
                     '{"syntax": "docker/dockerfile:1"}'):
            with self.subTest(text=text):
                self.fx.write("svc/Dockerfile", text + (base if text[0] != "{" else ""))
                self.assertIn("docker/dockerfile:1", sc.image_refs(self.fx.root))
        # Only parser directives at the very top count, and a repeated one ends them.
        for text in ("# a comment\n# syntax=docker/dockerfile:1\n", "\n# syntax=docker/dockerfile:1\n",
                     "  # syntax=docker/dockerfile:1\n", "#!a\n#!b\n# syntax=docker/dockerfile:1\n",
                     "# check=skip=all\n# check=skip=all\n# syntax=docker/dockerfile:1\n",
                     # Go's JSON decoder refuses NaN, so the document is not read.
                     '{"syntax": "docker/dockerfile:1", "x": NaN}'):
            with self.subTest(text=text):
                self.fx.write("svc/Dockerfile", text + (base if text[0] != "{" else ""))
                self.assertFalse([ref for ref in sc.image_refs(self.fx.root) if "dockerfile:" in ref])

    def test_sec_sc_11_a_compose_or_workflow_image_is_read_whole(self) -> None:
        cases = {
            "services:\n  app:\n    image: ${APP_IMAGE:?set APP_IMAGE first}\n": "${APP_IMAGE:?set APP_IMAGE first}",
            "services:\n  app:\n    image: \"debian:12\"  # quoted\n": "debian:12",
            "services:\n  app:\n    image: >-\n      debian:12\n": "(an image value this does not read: >-)",
            "services:\n  app:\n    image: ${APP_IMAGE:-}\n": "${APP_IMAGE:-}",
        }
        for text, ref in cases.items():
            with self.subTest(text=text):
                self.fx.write("deploy/docker-compose.yml", text)
                self.assertIn(ref, sc.image_refs(self.fx.root))
        self.fx.write("deploy/docker-compose.yml", "services: {}\n")
        # A job's container given as a string is its image; a matrix entry or a job named image is not one.
        self.fx.write(".github/workflows/build.yml", "jobs:\n  image:\n    strategy:\n      matrix:\n        include:\n"
                      "          - image: app\n    container: quay.io/pypa/manylinux_2_28_x86_64\n")
        refs = sc.image_refs(self.fx.root)
        self.assertIn("quay.io/pypa/manylinux_2_28_x86_64", refs)
        self.assertEqual([ref for ref in refs if "app" in ref or "read" in ref], [])

    def test_sec_sc_11_a_supplied_reference_is_listed_with_who_supplies_it(self) -> None:
        self.fx.write("deploy/docker-compose.yml", "services:\n  app:\n    image: ${APP_IMAGE:?}\n")
        self.assertIn("${APP_IMAGE:?} is pinned by tag only", self.assertOnly("IMAGE-PIN")[0].message)
        path = self.fx.root / "contracts/supply-chain/image-pins.json"
        pins = json.loads(path.read_text(encoding="utf-8"))
        pins["tagOnly"].append({"ref": "${APP_IMAGE:?}", "category": "supplied", "files": ["deploy/docker-compose.yml"]})
        path.write_text(json.dumps(pins), encoding="utf-8")
        self.assertEqual(sc.run_checks(self.fx.root), [])
        self.fx.write("deploy/docker-compose.yml", "services:\n  app:\n    image: debian:12\n")
        pins["tagOnly"][-1]["ref"] = "debian:12"
        path.write_text(json.dumps(pins), encoding="utf-8")
        self.assertIn("debian:12 names its image", self.assertOnly("IMAGE-PIN")[0].message)

class TestShippedImagesRefreshDebianPackages(SupplyChainCase):
    """A shipped image on a digest-pinned Debian base upgrades the base layer's packages when it is built."""

    BASE = "FROM python:3.12-slim@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f\n"

    def test_an_install_without_an_upgrade_fails(self) -> None:
        self.fx.write("deployment/sandbox/Dockerfile", self.BASE + textwrap.dedent("""\
            RUN apt-get update --error-on=any && \\
                apt-get install -y --no-install-recommends curl \\
                && rm -rf /var/lib/apt/lists/*
            # apt-get upgrade   (a comment is not a step)
            """))
        findings = self.assertOnly("IMAGE-OS-REFRESH")
        self.assertEqual(findings[0].path, "deployment/sandbox/Dockerfile")

    def test_an_upgrade_in_the_update_step_passes(self) -> None:
        self.fx.write("deployment/sandbox/Dockerfile", self.BASE + textwrap.dedent("""\
            RUN apt-get update --error-on=any && \\
                apt-get upgrade -y --no-install-recommends && \\
                apt-get install -y --no-install-recommends curl
            """))
        self.assertEqual(sc.run_checks(self.fx.root), [])

    def test_a_simulated_upgrade_fails(self) -> None:
        for upgrade in ("apt-get --simulate upgrade", "apt-get -s upgrade", "apt-get upgrade -s", "apt-get -sy upgrade",
                        "apt-get --dry-run dist-upgrade", "apt-get --just-print upgrade", "apt-get -o APT::Get::Simulate=true upgrade",
                        "apt-get upgrade -o APT::Get::Simulate=true", "apt-get upgrade --option APT::Get::Simulate=true",
                        "apt-get upgrade --option=APT::Get::Simulate=1", "apt-get -oAPT::Get::Simulate=true upgrade",
                        "apt-get upgrade -d", "apt-get --download-only upgrade", "apt-get -yd upgrade",
                        "apt-get upgrade -o APT::Get::Download-Only=true", "apt-get --print-uris upgrade",
                        'apt-get upgrade -o APT::Get::Simulate="true"', 'apt-get upgrade -o "APT::Get::Simulate=true"',
                        "apt-get upgrade -o 'APT::Get::Simulate=true'", 'apt-get "--simulate" upgrade',
                        "apt-get upgrade -o APT::Get::Simulate=enable", "apt-get upgrade -o APT::Get::Simulate=with",
                        "apt-get upgrade -o APT::Get::Download-Only=Enable", "apt-get upgrade -o APT::Get::Print-URIs=with",
                        "apt-get upgrade -o APT::Get::Simulate=01", "apt-get upgrade -o=APT::Get::Simulate=true",
                        "apt-get -qo APT::Get::Simulate=true upgrade",
                        # apt matches long names without regard to case, and takes a boolean after any word and a dash.
                        "apt-get --Simulate upgrade", "apt-get --SIMULATE upgrade", "apt-get --Dry-Run upgrade",
                        "apt-get --Download-Only upgrade", "apt-get --Print-URIs upgrade", "apt-get --Option=APT::Get::Simulate=true upgrade",
                        "apt-get --enable-simulate upgrade", "apt-get --with-download-only upgrade", "apt-get --yes-s upgrade",
                        "apt-get --Enable-Simulate upgrade"):
            with self.subTest(upgrade=upgrade):
                self.fx.write("deployment/sandbox/Dockerfile", self.BASE + f"RUN apt-get update --error-on=any && {upgrade} && apt-get install -y curl\n")
                self.assertOnly("IMAGE-OS-REFRESH")

    def test_a_simulated_update_does_not_count_as_the_update(self) -> None:
        self.fx.write("deployment/sandbox/Dockerfile",
                      self.BASE + "RUN apt-get update -o APT::Get::Simulate=true && apt-get upgrade -y\n")
        self.assertOnly("IMAGE-OS-REFRESH")

    def test_an_option_value_is_not_read_as_the_subcommand(self) -> None:
        for run in ("apt-get -o Acquire::Retries=3 update --error-on=any && apt-get -y upgrade",
                    "apt-get -t bookworm update --error-on=any && apt-get -t bookworm upgrade -y",
                    "apt-get --option Acquire::Retries=3 update --error-on=any && apt-get --target-release=bookworm upgrade -y",
                    "apt-get -c /etc/apt/x.conf update --error-on=any && apt-get -qy -o Dpkg::Options::=--force-confold dist-upgrade"):
            with self.subTest(run=run):
                self.fx.write("deployment/sandbox/Dockerfile", self.BASE + f"RUN {run}\n")
                self.assertEqual(sc.run_checks(self.fx.root), [])

    def test_an_upgrade_in_a_shell_comment_or_before_the_update_fails(self) -> None:
        for run in ("RUN apt-get update --error-on=any && apt-get install -y curl # apt-get upgrade\n",
                    "RUN apt-get update --error-on=any && \\\n    apt-get install -y curl # see below \\\n    && apt-get upgrade -y\n",
                    "RUN apt-get upgrade -y && apt-get update --error-on=any\n"):
            with self.subTest(run=run):
                self.fx.write("deployment/sandbox/Dockerfile", self.BASE + run)
                self.assertOnly("IMAGE-OS-REFRESH")

    def refreshes(self, run: str) -> bool:
        self.fx.write("deployment/sandbox/Dockerfile", self.BASE + f"RUN {run}\n")
        return sc.check_os_refresh(self.fx.root) == []

    def test_apt_get_counts_only_as_the_command_run(self) -> None:
        for run in ("echo apt-get update && echo apt-get upgrade", "apt-get update && echo apt-get upgrade -y",
                    'echo "&&" apt-get update ";" apt-get upgrade -y', "echo apt-get update \\&\\& apt-get upgrade -y",
                    "apt-get update && xargs apt-get upgrade -y < /dev/null"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))
        for run in ("DEBIAN_FRONTEND=noninteractive apt-get update && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y",
                    "env DEBIAN_FRONTEND=noninteractive apt-get update && env -u X apt-get upgrade -y",
                    "sudo -E apt-get update && sudo -u root env A=1 /usr/bin/apt-get upgrade -y",
                    "apt-get update >/dev/null 2>&1 && apt-get upgrade -y 2>&1 && apt-get install -y curl"):
            with self.subTest(run=run):
                self.assertTrue(self.refreshes(run))

    def test_an_upgrade_that_can_run_after_a_failed_update_fails(self) -> None:
        for run in ("apt-get update || apt-get upgrade -y", "true || apt-get update && apt-get upgrade -y",
                    "apt-get update || true && apt-get upgrade -y", "apt-get update; apt-get upgrade -y",
                    "apt-get update && apt-get upgrade -y &",
                    "apt-get update | tee /tmp/log && apt-get upgrade -y", "set -e; apt-get update && true; apt-get upgrade -y",
                    "set -e; set +e; apt-get update; apt-get upgrade -y", "set -e; apt-get update || true; apt-get upgrade -y",
                    "set -e; set +e && true; apt-get update; apt-get upgrade -y",
                    "set -e; true && set +o errexit; apt-get update; apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))
        self.assertFalse(sc._refreshes("apt-get update\napt-get upgrade -y"), "a newline separates like ;")
        self.assertTrue(sc._refreshes("set -e\napt-get update\napt-get upgrade -y"))

    def test_an_upgrade_the_shell_can_skip_while_the_step_succeeds_fails(self) -> None:
        # An earlier good update does not help when the upgrade's own list can pass over it and the step still exits 0.
        for run in ("set -o errexit; apt-get update; true || apt-get upgrade -y",
                    "set -e; apt-get update; true || apt-get dist-upgrade -y",
                    "set -e; apt-get update; apt-get install -y curl || apt-get upgrade -y",
                    "set -e; apt-get update; false && apt-get upgrade -y; true",
                    "false && apt-get update && apt-get upgrade -y; true",
                    "apt-get install -y curl && apt-get update && apt-get upgrade -y; true",
                    "apt-get update && apt-get upgrade -y; true",
                    "apt-get update && apt-get upgrade -y; rm -rf /var/lib/apt/lists/*",
                    "apt-get update && apt-get upgrade -y || true",
                    "set -e; apt-get update; exit 0; apt-get upgrade -y",
                    "apt-get update || exit 0; apt-get upgrade -y",
                    "set -e; apt-get update; exec true; apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))

    def test_set_e_counts_only_as_an_option(self) -> None:
        for run in ("set -- -e; apt-get update; apt-get upgrade -y", "set -x -- -e; apt-get update; apt-get upgrade -y",
                    "set foo -e; apt-get update; apt-get upgrade -y", "set - -e; apt-get update; apt-get upgrade -y",
                    "set -- -o errexit; apt-get update; apt-get upgrade -y",
                    "set -e | true; apt-get update; apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))

    def test_a_step_with_shell_syntax_the_rule_does_not_read_fails(self) -> None:
        # Here-document bodies, subshells, command substitutions, compound commands, traps, aliases and eval are not
        # followed, so a step that uses them does not count, rather than be read as a plain list of commands.
        for run in ("cat <<'EOF'\napt-get update && apt-get upgrade -y\nEOF", "cat <<EOF\napt-get update && apt-get upgrade -y\nEOF",
                    "cat <<-EOF\napt-get update && apt-get upgrade -y\nEOF",
                    "if false; then\napt-get update && apt-get upgrade -y\nfi",
                    "while false; do apt-get update && apt-get upgrade -y; done",
                    "(true; apt-get update && apt-get upgrade -y) || true",
                    "{ true; apt-get update && apt-get upgrade -y; } || true",
                    "echo $(true; apt-get update && apt-get upgrade -y)",
                    'echo "$(true; apt-get update && apt-get upgrade -y)"',
                    "echo `true; apt-get update && apt-get upgrade -y`",
                    "! apt-get update && apt-get upgrade -y",
                    "trap 'exit 0' EXIT; apt-get update && apt-get upgrade -y",
                    "alias apt-get=true\napt-get update && apt-get upgrade -y",
                    "eval 'exit 0'; apt-get update && apt-get upgrade -y",
                    "f() { :; }; apt-get update && apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertFalse(sc._refreshes(run))

    def test_a_builtin_run_through_command_counts_as_that_builtin(self) -> None:
        for run in ("set -e; command set +e; apt-get update; apt-get upgrade -y",
                    "set -e; command -p set +e; apt-get update; apt-get upgrade -y",
                    "set -e; command -- set +o errexit; apt-get update; apt-get upgrade -y",
                    "set -e; command command set +e; apt-get update; apt-get upgrade -y",
                    "command eval 'exit 0'; apt-get update && apt-get upgrade -y",
                    "command exec true; apt-get update && apt-get upgrade -y",
                    "command exit 0; apt-get update && apt-get upgrade -y",
                    "command -p exit 0; apt-get update && apt-get upgrade -y",
                    "command -- return 0; apt-get update && apt-get upgrade -y",
                    "command trap 'exit 0' EXIT; apt-get update && apt-get upgrade -y",
                    "command alias apt-get=true\napt-get update && apt-get upgrade -y",
                    "command . /dev/null; apt-get update && apt-get upgrade -y",
                    "apt-get update && command -v apt-get upgrade -y", "apt-get update && command -V apt-get upgrade -y",
                    "set -e; command -x set -e; apt-get update; apt-get upgrade -y",
                    # Whether these run the builtin in the shell itself differs between dash and bash.
                    "set -e; builtin set +e; apt-get update; apt-get upgrade -y",
                    "set -e; time set +e; apt-get update; apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertFalse(sc._refreshes(run))
        for run in ("command apt-get update && command apt-get upgrade -y",
                    "command -p apt-get update && command -- apt-get upgrade -y",
                    "command set -e; apt-get update; apt-get upgrade -y",
                    "apt-get update && command apt-get upgrade -y || command exit 1"):
            with self.subTest(run=run):
                self.assertTrue(self.refreshes(run))

    def test_an_upgrade_after_the_update_under_set_e_or_with_a_guard_after_it_passes(self) -> None:
        for run in ("set -eux; apt-get update; apt-get upgrade -y", "set -euo pipefail; apt-get update; apt-get upgrade -y",
                    "set -o errexit; apt-get update; apt-get upgrade -y",
                    "set -e && apt-get update; apt-get upgrade -y", "set -e; true && apt-get update; apt-get upgrade -y",
                    "set -e -- x; apt-get update; apt-get upgrade -y",
                    "set -e; apt-get update; apt-get upgrade -y; true",
                    "apt-get update && apt-get upgrade -y || exit 1", "apt-get update && apt-get upgrade -y || exit",
                    "apt-get update || exit 1; apt-get upgrade -y",
                    "apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*",
                    "apt-get update && echo 'echo $(x) `y`' && apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertTrue(self.refreshes(run))

    def test_an_upgrade_counts_only_when_it_succeeds(self) -> None:
        for run in ("set -e; apt-get update; apt-get upgrade -y || true", "apt-get update && apt-get upgrade -y | tee /tmp/log",
                    "set -e; apt-get update; apt-get upgrade -y | cat", "apt-get update && apt-get dist-upgrade -y || :"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))
        for run in ("set -e; apt-get update; apt-get upgrade -y | tee /tmp/log; apt-get upgrade -y",
                    "apt-get update && apt-get upgrade -y >/tmp/log 2>&1 || exit 1"):
            with self.subTest(run=run):
                self.assertTrue(self.refreshes(run))

    def test_a_redirection_can_fail_before_the_command_runs(self) -> None:
        for run in ("true >/missing/out || exit 0; apt-get update && apt-get upgrade -y",
                    ": 2>/missing/out || exit 0; apt-get update && apt-get upgrade -y",
                    "set -e; set +e >/dev/null; apt-get update; apt-get upgrade -y",
                    "set -e >/missing/out; apt-get update; apt-get upgrade -y",
                    "exit 1 >/missing/out; true"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))
        for run in ("apt-get update >/dev/null 2>&1 && apt-get upgrade -y >/dev/null",
                    "set -e; apt-get update; apt-get upgrade -y; true >/dev/null"):
            with self.subTest(run=run):
                self.assertTrue(self.refreshes(run))

    def test_a_status_from_a_pipeline_of_several_commands_is_not_fixed(self) -> None:
        # Under pipefail (set -o pipefail, or a bash SHELL with it) a failure early in the pipeline is its status.
        for run in ("set -o pipefail; false | true || exit 0; apt-get update && apt-get upgrade -y",
                    "false | true || exit 0; apt-get update && apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))

    def test_a_wrapper_option_that_may_not_run_the_command_does_not_count(self) -> None:
        for run in ("apt-get update && env --help apt-get upgrade -y", "env --help apt-get update && env --help apt-get upgrade -y",
                    "apt-get update && env --version apt-get upgrade -y", "apt-get update && env -S 'apt-get upgrade -y'",
                    "apt-get update && sudo -l apt-get upgrade -y", "apt-get update && sudo --help apt-get upgrade -y",
                    "apt-get update && sudo -V apt-get upgrade -y", "apt-get update && sudo -En apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))
        for run in ("env -i PATH=/usr/bin apt-get update && env -u X -C / apt-get upgrade -y",
                    "sudo -E -u root apt-get update && sudo --preserve-env=PATH -uroot -n apt-get upgrade -y",
                    "env -- apt-get update && sudo -- apt-get upgrade -y", "env --unset=X apt-get update && apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertTrue(self.refreshes(run))

    def test_set_n_stops_the_step_and_an_unknown_set_option_is_not_read(self) -> None:
        for run in ("set -n; apt-get update && apt-get upgrade -y", "set -o noexec; apt-get update && apt-get upgrade -y",
                    "command set -n; apt-get update && apt-get upgrade -y", "set -en; apt-get update; apt-get upgrade -y",
                    "set -t; apt-get update && apt-get upgrade -y", "set -o onecmd; apt-get update && apt-get upgrade -y",
                    "set -k; apt-get update && apt-get upgrade -y", "set -o bogus; apt-get update && apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))
        for run in ("set -- -n; apt-get update && apt-get upgrade -y", "set +n; apt-get update && apt-get upgrade -y",
                    "set -o; apt-get update && apt-get upgrade -y", "set -eu -o pipefail; apt-get update; apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertTrue(self.refreshes(run))

    def test_each_o_of_a_set_cluster_takes_its_own_option_name(self) -> None:
        for run in ("set -oo verbose noexec; apt-get update && apt-get upgrade -y",
                    "set -oo errexit noexec; apt-get update && apt-get upgrade -y",
                    "set -oo noglob noexec; apt-get update && apt-get upgrade -y",
                    "set -oo allexport noexec; apt-get update && apt-get upgrade -y",
                    "set -ooo nounset xtrace noexec; apt-get update && apt-get upgrade -y",
                    "set -o verbose -o noexec; apt-get update && apt-get upgrade -y",
                    "set -e; set +oo verbose errexit; apt-get update; apt-get upgrade -y",
                    "set -oo verbose; apt-get update && apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))
        for run in ("set -oo xtrace errexit; apt-get update; apt-get upgrade -y",
                    "set -o xtrace -o errexit; apt-get update; apt-get upgrade -y",
                    "set +oo verbose noexec; apt-get update && apt-get upgrade -y",
                    "set -o verbose +o noexec; apt-get update && apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertTrue(self.refreshes(run))

    def test_an_exit_status_that_is_not_a_plain_number_is_any_status(self) -> None:
        for run in ("exit \u00b2", "apt-get update && apt-get upgrade -y; exit \u00b2", "exit \u0661; apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))
        self.assertTrue(self.refreshes("apt-get update && apt-get upgrade -y || exit 1; exit 0"))

    def test_a_parameter_expansion_as_the_command_or_a_set_word_is_not_read(self) -> None:
        for run in ("set -e; x=+e; set $x; apt-get update; apt-get upgrade -y",
                    'set -e; x=+e; set "$x"; apt-get update; apt-get upgrade -y',
                    "set -e; x=+e; set ${x}; apt-get update; apt-get upgrade -y",
                    "set -e; x=+e; command set $x; apt-get update; apt-get upgrade -y",
                    "set -e; x=+e; set -- a $x; apt-get update; apt-get upgrade -y",
                    "set -e; x=exit; $x 0; apt-get update && apt-get upgrade -y",
                    "set -e; x=exit; ${x} 0; apt-get update && apt-get upgrade -y",
                    'set -e; x=exit; "$x" 0; apt-get update && apt-get upgrade -y',
                    "set -e; x=exit; command $x 0; apt-get update && apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertFalse(self.refreshes(run))
        for run in ("set -e; set '$x'; apt-get update; apt-get upgrade -y", "set -e; set \\$x; apt-get update; apt-get upgrade -y",
                    "apt-get update && echo $HOME && apt-get upgrade -y",
                    "apt-get update && apt-get -o Dir::Cache=$cache upgrade -y", "A=$HOME apt-get update && apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertTrue(self.refreshes(run))

    def test_a_hash_inside_quotes_or_a_word_is_not_a_comment(self) -> None:
        for run in ("apt-get update && echo 'note # text' && apt-get upgrade -y",
                    'apt-get update && echo "note # text" && apt-get upgrade -y',
                    "apt-get update && apt-get -o Dir::Cache=/tmp/#cache upgrade -y",
                    "apt-get update && echo \\# && apt-get upgrade -y"):
            with self.subTest(run=run):
                self.assertTrue(self.refreshes(run))
        self.assertFalse(self.refreshes("apt-get update &&# apt-get upgrade -y"))
        self.assertFalse(self.refreshes("apt-get update 'unclosed && apt-get upgrade -y"))

    def test_run_flags_are_not_the_command(self) -> None:
        self.assertTrue(self.refreshes("--mount=type=cache,target=/var/cache/apt --network=default apt-get update && "
                                       "apt-get upgrade -y"))

    def test_a_comment_line_inside_a_continued_step_is_dropped_before_the_join(self) -> None:
        self.fx.write("deployment/sandbox/Dockerfile", self.BASE + textwrap.dedent("""\
            RUN apt-get update --error-on=any && \\
            # refresh the base layer
                apt-get upgrade -y && apt-get install -y curl
            """))
        self.assertEqual(sc.run_checks(self.fx.root), [])

    def test_an_upgrade_only_in_a_stage_the_image_does_not_build_on_fails(self) -> None:
        self.fx.write("deployment/sandbox/Dockerfile", textwrap.dedent("""\
            FROM node:24-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS node-runtime
            RUN apt-get update --error-on=any && apt-get upgrade -y
            """) + self.BASE + "COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node\nRUN apt-get update --error-on=any && apt-get install -y curl\n")
        self.assertOnly("IMAGE-OS-REFRESH")

    def test_an_upgrade_in_the_stage_the_image_is_built_from_passes(self) -> None:
        self.fx.write("deployment/sandbox/Dockerfile", self.BASE.replace("\n", " AS base\n") + textwrap.dedent("""\
            RUN apt-get update --error-on=any && apt-get upgrade -y
            FROM node:24-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS node-runtime
            FROM base
            COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
            """))
        self.assertEqual(sc.run_checks(self.fx.root), [])


    def test_a_here_document_body_is_not_a_step(self) -> None:
        for body in ("COPY <<EOF /notes.txt\nRUN apt-get update --error-on=any && apt-get upgrade -y\nEOF\n",
                     "COPY <<-'EOF' /notes.txt\nRUN apt-get update --error-on=any && apt-get upgrade -y\n\tEOF\n",
                     "ADD <<A /a <<B /b\nx\nA\nRUN apt-get update --error-on=any && apt-get upgrade -y\nB\n",
                     "RUN <<EOF\napt-get update --error-on=any && apt-get upgrade -y\nEOF\n"):
            with self.subTest(body=body):
                self.fx.write("deployment/sandbox/Dockerfile", self.BASE + body)
                self.assertOnly("IMAGE-OS-REFRESH")
        self.fx.write("deployment/sandbox/Dockerfile", self.BASE + "COPY <<EOF /notes.txt\nhello\nEOF\n"
                      "RUN apt-get update --error-on=any && apt-get upgrade -y\n")
        self.assertEqual(sc.run_checks(self.fx.root), [])

    def test_a_from_line_names_its_stage_through_a_global_arg(self) -> None:
        for ref in ("${BASE}", "$BASE", "${MISSING:-refreshed}"):
            with self.subTest(ref=ref):
                self.fx.write("deployment/sandbox/Dockerfile", "ARG BASE=refreshed\n" + self.BASE.replace("\n", " AS refreshed\n")
                              + f"RUN apt-get update --error-on=any && apt-get upgrade -y\nFROM {ref}\n")
                self.assertEqual(sc.run_checks(self.fx.root), [])
        # ${VAR+word} and ${VAR:+word} give the word when VAR is set, so the image is the other stage.
        for ref in ("${BASE:+stale}", "${BASE+stale}"):
            with self.subTest(ref=ref):
                self.fx.write("deployment/sandbox/Dockerfile", "ARG BASE=refreshed\n" + self.BASE.replace("\n", " AS refreshed\n")
                              + "RUN apt-get update --error-on=any && apt-get upgrade -y\n"
                              + self.BASE.replace("\n", " AS stale\n") + f"FROM {ref}\n")
                self.assertOnly("IMAGE-OS-REFRESH")

    def test_a_value_option_is_not_read_as_the_subcommand(self) -> None:
        # Each of these takes the next word as its value (apt-private/private-cmndline.cc), so the subcommand is install.
        for option in ("-S", "--snapshot", "--comment", "--Comment", "--solver", "--planner", "--with-source", "-e", "--error-on"):
            with self.subTest(option=option):
                self.assertNotEqual(sc._apt_get(["apt-get", option, "upgrade", "install", "curl"]), "upgrade")
        self.assertEqual(sc._apt_get(["apt-get", "-y", "upgrade"]), "upgrade")
        self.assertEqual(sc._apt_get(["apt-get", "-t", "-y", "upgrade"]), "upgrade", "a value never starts with -")
        self.assertEqual(sc._apt_get(["apt-get", "--", "upgrade"]), "upgrade")

    def test_a_from_line_with_a_parameter_operator_not_read_names_no_stage(self) -> None:
        # BuildKit applies #, ##, %, %%, / and // to the ARG value; the stage they name is not worked out here.
        for ref in ("${BASE#x}", "${BASE##*/}", "${BASE%x}", "${BASE%%-*}", "${BASE/refreshed/stale}", "${BASE//e/e}",
                    "${BASE:-${OTHER#x}}"):
            with self.subTest(ref=ref):
                self.fx.write("deployment/sandbox/Dockerfile", "ARG BASE=refreshed\n" + self.BASE.replace("\n", " AS refreshed\n")
                              + f"RUN apt-get update --error-on=any && apt-get upgrade -y\nFROM {ref}\n")
                self.assertIn("IMAGE-OS-REFRESH", {f.rule for f in sc.run_checks(self.fx.root)})
        self.assertEqual(sc._expand("${BASE%x}", {"BASE": "a"}), "${BASE%x}")
        self.assertEqual(sc._expand("${BASE:-b}", {"BASE": "a"}), "a")

    def test_an_arg_default_is_expanded_where_it_is_declared(self) -> None:
        refreshed = self.BASE.replace("\n", " AS refreshedstale\n") + "RUN apt-get update --error-on=any && apt-get upgrade -y\n"
        stale = self.BASE.replace("\n", " AS stale\n")
        # An operator that reaches FROM through an ARG's value, at any depth, leaves the reference unread.
        for args in ("ARG BASE=refreshedstale\nARG STAGE=${BASE#refreshed}\n",
                     "ARG BASE=refreshedstale\nARG STAGE=${BASE/refreshedstale/stale}\n",
                     "ARG BASE=refreshedstale\nARG S1=${BASE#refreshed}\nARG S2=${S1}\nARG STAGE=$S2\n",
                     "ARG BASE=refreshedstale\nARG STAGE=${MISSING:-${BASE%x}}\n",
                     # BuildKit expands a default when it reads the ARG, so a later ARG is not seen, and
                     # neither is the ARG itself before it is set.
                     "ARG STAGE=${BASE}\nARG BASE=refreshedstale\n", "ARG STAGE=${STAGE}\n",
                     # A single-quoted default is the text as written.
                     "ARG BASE=refreshedstale\nARG STAGE='${BASE}'\n"):
            with self.subTest(args=args):
                self.fx.write("deployment/sandbox/Dockerfile", args + refreshed + stale + "FROM ${STAGE}\n")
                self.assertIn("IMAGE-OS-REFRESH", {f.rule for f in sc.run_checks(self.fx.root)})
        for args in ("ARG BASE=refreshedstale\nARG STAGE=${BASE}\n", "ARG X=refreshedstale\nARG Y=${X}\nARG STAGE=${Y:-stale}\n",
                     "ARG STAGE=refreshedstale\nARG STAGE=${STAGE}\n", "ARG BASE=refreshedstale\nARG STAGE=${MISSING:-${BASE}}\n",
                     'ARG BASE=refreshedstale\nARG STAGE="${BASE}"\n'):
            with self.subTest(args=args):
                self.fx.write("deployment/sandbox/Dockerfile", args + refreshed + stale + "FROM ${STAGE}\n")
                self.assertEqual(sc.run_checks(self.fx.root), [])
        self.assertEqual(sc._expand("${A:-${B}}", {"B": "x"}), "x")
        self.assertEqual(sc._expand("${A:+${B#x}}", {}), "${A:+${B#x}}", "an unread form counts even in a word not used")

    def test_a_pinned_arg_cut_to_a_tag_is_not_taken_as_pinned(self) -> None:
        digest = "sha256:" + "0" * 64
        self.fx.write("deployment/sandbox/Dockerfile", f"ARG PINNED=python:3.12-slim@{digest}\nARG FLOATING=${{PINNED%@{digest}}}\n"
                      "FROM ${FLOATING}\nRUN apt-get update --error-on=any && apt-get upgrade -y\n")
        self.assertIn("${FLOATING}", {f.message.split(" ")[0] for f in sc.run_checks(self.fx.root) if f.rule == "IMAGE-PIN"})

    def test_a_name_with_no_value_is_empty_and_the_rest_of_the_reference_is_kept(self) -> None:
        # BuildKit gives "" for a name with no value (shell/lex.go processDollar; SkipUnsetEnv is only for RUN).
        tag = self.BASE.split()[1].split("@")[0]
        for ref in (f"{tag}${{TAG}}", f"{tag}${{UNSET:-$ALSO}}", f"{tag}$TAG", f"{tag}$1", f"{tag}${{10}}", f"{tag}$@"):
            with self.subTest(ref=ref):
                self.fx.write("deployment/sandbox/Dockerfile", f"FROM {ref}\nRUN apt-get update --error-on=any && apt-get upgrade -y\n")
                self.assertEqual([f.message.split(" ")[0] for f in self.assertOnly("IMAGE-PIN")], [tag])
        refreshed = self.BASE.replace("\n", " AS refreshed\n") + "RUN apt-get update --error-on=any && apt-get upgrade -y\n"
        for ref in ("refreshed${UNSET}", "refreshed$1", "refreshed${UNSET:-$ALSO}", 're"fresh"\'ed\''):
            with self.subTest(ref=ref):
                self.fx.write("deployment/sandbox/Dockerfile", refreshed + self.BASE.replace("\n", " AS stale\n") + f"FROM {ref}\n")
                self.assertEqual(sc.run_checks(self.fx.root), [])
        self.fx.write("deployment/sandbox/Dockerfile", refreshed + self.BASE.replace("\n", " AS stale\n") + "FROM stale${UNSET}\n")
        self.assertOnly("IMAGE-OS-REFRESH")

    def test_an_arg_set_to_nothing_is_set(self) -> None:
        refreshed = self.BASE.replace("\n", " AS refreshed\n") + "RUN apt-get update --error-on=any && apt-get upgrade -y\n"
        stale = self.BASE.replace("\n", " AS refreshedstale\n")
        for args in ("ARG TAG=\n", 'ARG TAG=""\n', "ARG TAG=''\n", "ARG TAG=x\nARG TAG=\n", "ARG TAG=\nARG TAG\n",
                     "ARG A=1 TAG= B=2\n"):
            with self.subTest(args=args):
                self.fx.write("deployment/sandbox/Dockerfile", args + refreshed + stale + "FROM refreshed${TAG-stale}\n")
                self.assertEqual(sc.run_checks(self.fx.root), [])
        # :- takes an empty value as unset; an ARG with no value may be set by a build argument.
        for args, ref in (("ARG TAG=\n", "refreshed${TAG:-stale}"), ("ARG TAG\n", "refreshed${TAG-stale}")):
            with self.subTest(args=args, ref=ref):
                self.fx.write("deployment/sandbox/Dockerfile", args + refreshed + stale + f"FROM {ref}\n")
                self.assertIn("IMAGE-OS-REFRESH", {f.rule for f in sc.run_checks(self.fx.root)})

    def test_a_dockerfile_is_split_into_steps_as_buildkit_splits_it(self) -> None:
        refreshed = self.BASE.replace("\n", " AS refreshed\n")
        step = "RUN apt-get update --error-on=any && apt-get upgrade -y"
        for text in (
                # With a backtick escape, a backslash does not continue the line, so the final stage is the second.
                "# escape=`\n" + refreshed + step + " \\\n" + self.BASE,
                # BuildKit's frontends differ on whether this opens a here-document.
                self.BASE + "COPY << EOF /notes.txt\n" + step + "\nEOF\n",
                # A stage is named in lower case and a FROM is matched as written.
                refreshed + step + "\nFROM REFRESHED\n"):
            with self.subTest(text=text):
                self.fx.write("deployment/sandbox/Dockerfile", text)
                self.assertIn("IMAGE-OS-REFRESH", {f.rule for f in sc.run_checks(self.fx.root)})
        for text in ("# escape=`\n" + self.BASE + "RUN apt-get update --error-on=any && `\n    apt-get upgrade -y\n",
                     self.BASE + "RUN apt-get update --error-on=any && \\\n\n    apt-get upgrade -y\n",
                     self.BASE + "RUN apt-get update --error-on=any && \\\n  # a comment\n    apt-get upgrade -y\n",
                     self.BASE + 'RUN --mount="type=cache,target=/var/cache/apt" --network=default ' + step[4:] + "\n",
                     self.BASE + "COPY <<EOF /notes.txt\nFROM python:3.12-slim\nEOF\n" + step + "\n"):
            with self.subTest(text=text):
                self.fx.write("deployment/sandbox/Dockerfile", text)
                self.assertEqual(sc.run_checks(self.fx.root), [])

    def test_a_dockerfile_is_read_with_go_s_whitespace_case_and_lines(self) -> None:
        step = "RUN apt-get update --error-on=any && apt-get upgrade -y"
        # BuildKit splits lines at \n only, so this is one LABEL instruction and no step runs.
        for sep in ("\x85", "\u2028", "\x1c", "\v"):
            with self.subTest(sep=sep):
                self.fx.write("deployment/sandbox/Dockerfile", self.BASE + f"LABEL note=x{sep}{step}\n")
                self.assertOnly("IMAGE-OS-REFRESH")
        # strings.ToLower gives i for U+0130, so FROM i names the stage.
        self.fx.write("deployment/sandbox/Dockerfile", self.BASE.replace("\n", " AS \u0130\n") + step + "\nFROM i\n")
        self.assertEqual(sc.run_checks(self.fx.root), [])
        # An escape directive under a #! line is not one, so the backtick does not continue the line.
        self.fx.write("deployment/sandbox/Dockerfile", "#!/usr/bin/env docker\n# escape=`\n" + self.BASE
                      + "RUN apt-get update --error-on=any && `\n    apt-get upgrade -y\n")
        self.assertOnly("IMAGE-OS-REFRESH")
        # Another frontend reads the file its own way.
        digest = "@sha256:" + "0" * 64
        for syntax, ok in ((f"docker/dockerfile:1.29.0{digest}", True), (f"example/frontend:1{digest}", False)):
            with self.subTest(syntax=syntax):
                self.fx.write("deployment/sandbox/Dockerfile", f"# syntax={syntax}\n" + self.BASE + step + "\n")
                self.assertEqual("IMAGE-OS-REFRESH" in {f.rule for f in sc.run_checks(self.fx.root)}, not ok)

    def test_a_reference_left_with_a_parameter_is_not_taken_as_pinned(self) -> None:
        digest = "sha256:" + "0" * 64
        self.fx.write("deployment/sandbox/Dockerfile", f"ARG D={digest}\nFROM python@${{D%%x}}\n"
                      "RUN apt-get update --error-on=any && apt-get upgrade -y\n")
        self.assertIn("python@${D%%x}", {m for f in sc.run_checks(self.fx.root) if f.rule == "IMAGE-PIN" for m in [f.message.split(" ")[0]]})

    def test_an_update_that_ignores_a_failed_index_fetch_fails(self) -> None:
        # apt keeps the last of --error-on and -o APT::Update::Error-Mode, and a -c config file may set it too.
        for update in ("apt-get update", "apt-get update --error-on=persistent", "apt-get update -o APT::Update::Error-Mode=persistent",
                       "apt-get update --error-on=any --error-on=persistent", "apt-get update --error-on=any -o APT::Update::Error-Mode=",
                       "apt-get update -o APT::Update::Error-Mode=any -o APT::Update::Error-Mode=persistent",
                       "apt-get update --error-on=any --option=APT::Update::Error-Mode=persistent",
                       "apt-get -oAPT::Update::Error-Mode=any update --error-on=persistent",
                       "apt-get update --error-on=any -c /etc/apt/strict.conf",
                       # The mode is case-sensitive: apt refuses ANY as an unknown mode, so the update always fails.
                       "apt-get update --error-on=ANY", "apt-get update -o APT::Update::Error-Mode=Any",
                       "apt-get update --error-on=any --Error-On=persistent", "apt-get update --error-on=any --Error-On persistent",
                       "apt-get update --error-on=any --Option=APT::Update::Error-Mode=persistent",
                       "apt-get update --error-on=any --OPTION APT::Update::Error-Mode=persistent",
                       "apt-get update --error-on=any -e persistent", "apt-get update --error-on=any -epersistent",
                       "apt-get update -e any -o APT::Update::Error-Mode=persistent", "apt-get update -e any --error-on persistent"):
            with self.subTest(update=update):
                self.fx.write("deployment/sandbox/Dockerfile", self.BASE + f"RUN {update} && apt-get upgrade -y\n")
                self.assertOnly("IMAGE-OS-UPDATE")
        for update in ("apt-get update --error-on=any", "apt-get --error-on any update", "apt-get update -o APT::Update::Error-Mode=any",
                       "apt-get -oAPT::Update::Error-Mode=any update", "apt-get update --option=APT::Update::Error-Mode=any",
                       "apt-get update --error-on=persistent --error-on=any", "apt-get update -o APT::Update::Error-Mode=persistent --error-on=any",
                       "apt-get update -o=APT::Update::Error-Mode=any", "apt-get update --option APT::Update::Error-Mode=any",
                       "apt-get update -qo APT::Update::Error-Mode=any", "apt-get update -o apt::update::error-mode=any",
                       "apt-get update --error-on=any -o APT::Update::Error-Mode",
                       # apt matches long option names without regard to case, and -e is --error-on.
                       "apt-get update --Error-On=any", "apt-get update --ERROR-ON any", "apt-get update --OPTION APT::Update::Error-Mode=any",
                       "apt-get update -e any", "apt-get update -eany", "apt-get update -e=any", "apt-get update -qe any",
                       "apt-get update -e persistent --error-on=any", "apt-get update --error-on=persistent -e any"):
            with self.subTest(update=update):
                self.fx.write("deployment/sandbox/Dockerfile", self.BASE + f"RUN {update} && apt-get upgrade -y\n")
                self.assertEqual(sc.run_checks(self.fx.root), [])


class TestSecD11FetchedCode(SupplyChainCase):
    """SEC-D-11: code fetched while building an image or running a CI job is pinned and checked before it runs."""

    def test_sec_d_11_the_fixture_has_no_fetched_code(self) -> None:
        self.assertEqual(sc.check_fetched_code(self.fx.root), [])

    def test_sec_d_11_a_remote_installer_piped_to_a_shell_fails(self) -> None:
        for line in ("RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash -",
                     "RUN curl https://sh.rustup.rs -sSf | sh -s -- -y --default-toolchain stable",
                     "RUN wget -qO- https://x.example/i.sh | sudo -E bash",
                     "RUN curl -fsSL https://x.example/i | sudo bash -s --",
                     "RUN curl -s https://x.example/i |bash",
                     "RUN curl -s https://x.example/i | /bin/sh",
                     "RUN curl -s https://x.example/i | env FOO=1 bash",
                     "RUN curl -s https://x.example/i.py | python3 -",
                     "RUN curl -s https://x.example/i.pl | perl",
                     "RUN curl -s https://x.example/i | zsh",
                     "RUN apt-get update && \\\n    curl -s https://x.example/i | bash"):
            with self.subTest(line=line):
                self.fx.write("svc/Dockerfile", "FROM scratch\n" + line + "\n")
                self.assertIn("PIPE-SHELL", self.fx.rules())

    def test_sec_d_11_the_pipe_scan_is_linear_in_env_assignments(self) -> None:
        # Each `env !==!` split two ways before: 30 of them took minutes (CodeQL py/redos).
        line = "curl x | " + "env !==! " * 5000 + "!"
        started = time.perf_counter()
        self.assertIsNone(sc._PIPE_SHELL.search(line))
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertIsNotNone(sc._PIPE_SHELL.search("curl -s https://x.example/i | env B=x=y bash"))

    def test_sec_d_11_a_pipe_in_a_workflow_or_a_composite_action_fails(self) -> None:
        self.fx.write(".github/workflows/x.yml", "jobs:\n  a:\n    steps:\n      - run: curl -fsSL https://get.x.example | bash\n")
        self.assertOnly("PIPE-SHELL")
        self.fx.write(".github/workflows/x.yml", "jobs: {}\n")
        self.fx.write(".github/actions/a/action.yml", "runs:\n  steps:\n    - run: wget -O- https://x.example | sh\n      shell: bash\n")
        self.assertOnly("PIPE-SHELL")

    def test_sec_d_11_a_response_read_as_data_is_not_a_pipe_to_a_shell(self) -> None:
        self.fx.write("scripts/probe.sh", "v=\"$(curl -fsSL https://api.x.example | python3 -c 'import json,sys; print(1)')\"\n"
                      "echo 'curl https://x | bash'  # a message, not a command\n")
        self.assertEqual(sc.check_fetched_code(self.fx.root), [])

    def test_sec_d_11_a_downloaded_archive_or_binary_must_be_checked(self) -> None:
        for line in ('curl -fsSL -o /tmp/tool.zip "https://x.example/tool.zip"',
                     "curl -fsSLo kind https://kind.sigs.k8s.io/dl/v0.1/kind-linux-amd64 && sudo install kind /usr/local/bin/kind",
                     "wget -O /usr/local/bin/tool https://x.example/tool",
                     "curl -fsSL https://x.example/t.tar.gz | tar -xz",
                     "curl -fsSL https://x.example/t.tgz > t.tgz"):
            with self.subTest(line=line):
                self.fx.write(".github/workflows/x.yml", f"jobs:\n  a:\n    steps:\n      - run: |\n          {line}\n")
                self.assertOnly("DOWNLOAD-HASH")

    def test_sec_d_11_a_download_checked_against_a_pinned_sum_passes(self) -> None:
        for check in ('echo "${SUM}  /tmp/tool.zip" | sha256sum -c -', "shasum -a 256 -c tool.sha256",
                      "cosign verify-blob --bundle t.sigstore /tmp/tool.zip"):
            with self.subTest(check=check):
                self.fx.write(".github/workflows/x.yml", "jobs:\n  a:\n    steps:\n      - run: |\n"
                              '          curl -fsSL -o /tmp/tool.zip "https://x.example/tool.zip"\n'
                              f"          {check}\n")
                self.assertEqual(sc.check_fetched_code(self.fx.root), [])

    def test_sec_d_11_an_upload_is_not_a_download(self) -> None:
        self.fx.write(".github/workflows/x.yml", "jobs:\n  a:\n    steps:\n      - run: |\n"
                      '          curl -s -X POST "$URL" -F "file=@reports.zip"\n')
        self.assertEqual(sc.check_fetched_code(self.fx.root), [])


class TestR41SupplyFu10OperatorScripts(SupplyChainCase):
    """R41SUPPLY-FU-10: a shell script an operator runs installs only downloads checked against a checksum it
    carries; a checksum fetched from the download's own server is not a pin."""

    VERIFY_FN = ('verify_pinned() {\n  printf \'%s  %s\\n\' "$(pinned "$2")" "$1" | sha256sum -c --status - || exit 1\n}\n')

    def script(self, body: str) -> list[sc.Finding]:
        self.fx.write("deployment/helm/aws/install-deps.sh", "#!/usr/bin/env bash\n" + body)
        return sc.check_fetched_code(self.fx.root)

    def test_r41supply_fu_10_an_unchecked_binary_or_archive_fails(self) -> None:
        for body in ('curl -fsSL -o "$TMP/kubectl" "$url"\ninstall -m 0755 "$TMP/kubectl" "$BIN_DIR/kubectl"\n',
                     'curl -Lo ./kind https://kind.sigs.k8s.io/dl/v0.20.0/kind-linux-amd64\nchmod +x ./kind\n',
                     'curl -fsSL -o "$TMP/awscliv2.zip" "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip"\n',
                     'wget -qO "$T/h.tgz" "$U"\ntar -xzf "$T/h.tgz" -C "$T"\n'):
            with self.subTest(body=body):
                self.assertEqual([f.rule for f in self.script(body)], ["DOWNLOAD-HASH"])

    def test_r41supply_fu_10_the_base_install_deps_fails(self) -> None:
        # The base compared against a sum read from the same server (and the Linux AWS CLI against nothing).
        body = ('verify_sha256() { [[ "$(sha256_of "$1")" == "$2" ]] || die mismatch; }\n'
                'curl -fsSL -o "$TMP/kubectl" "$url"\n'
                'verify_sha256 "$TMP/kubectl" "$(curl -fsSL "${url}.sha256" | awk \'{print $1}\')"\n'
                'install -m 0755 "$TMP/kubectl" "$BIN_DIR/kubectl"\n')
        self.assertEqual([f.rule for f in self.script(body)], ["DOWNLOAD-HASH"])

    def test_r41supply_fu_10_a_checksum_fetched_beside_the_download_is_not_a_pin(self) -> None:
        for body in (self.VERIFY_FN + 'curl -fsSL -o "$T/helm.tgz" "$U"\n'
                     'verify_pinned "$T/helm.tgz" "$(curl -fsSL "$U.sha256sum")"\ntar -xzf "$T/helm.tgz"\n',
                     'curl -fsSL -o "$d/g.tar.bz2" "$u/g.tar.bz2" \\\n  || ! curl -fsSL -o "$d/g.tar.bz2.sha512" "$u/g.tar.bz2.sha512"\n'
                     '(cd "$d" && sha512sum -c g.tar.bz2.sha512)\ntar -xjf "$d/g.tar.bz2" -C "$d"\n'):
            with self.subTest(body=body):
                findings = self.script(body)
                self.assertEqual([f.rule for f in findings], ["DOWNLOAD-HASH"])
                self.assertIn("proves the transfer", findings[0].message)

    def test_r41supply_fu_10_a_download_checked_against_a_carried_pin_passes(self) -> None:
        for body in (self.VERIFY_FN + 'curl -fsSL -o "$TMP/kubectl" "$url"\nverify_pinned "$TMP/kubectl" kubectl-linux\n'
                     'install -m 0755 "$TMP/kubectl" "$BIN_DIR/kubectl"\n',
                     'curl -fsSLo ./kind https://x.example/kind\necho "${KIND_SHA256}  ./kind" | sha256sum -c -\nchmod +x ./kind\n'):
            with self.subTest(body=body):
                self.assertEqual(self.script(body), [])

    def test_r41supply_fu_10_data_a_script_fetches_is_not_code(self) -> None:
        self.assertEqual(self.script('curl -fsSL -o "${STATE}/policy.json" "$POLICY_URL"\n'
                                     'aws iam create-policy --policy-document "file://${STATE}/policy.json"\n'
                                     'curl -sf -o /dev/null https://1.1.1.1/ && sh -c true\n'), [])

    def test_r41supply_fu_10_the_repository_scripts_pass(self) -> None:
        for rel in ("deployment/helm/aws/install-deps.sh", "deployment/helm/local-setup-kind-cluster.sh",
                    "deployment/docker-compose/install.sh"):
            with self.subTest(script=rel):
                self.assertEqual(sc.check_operator_downloads(REAL_REPO / rel, rel), [])


class TestSecD11ActionPins(SupplyChainCase):
    """SEC-D-11: every non-local action is a 40-hex commit; a tag can be moved onto other code."""

    def test_sec_d_11_a_tag_pinned_action_fails(self) -> None:
        for ref in ("actions/checkout@v4", "actions/setup-python@v5.1.0", "sigstore/cosign-installer@main",
                    "actions/checkout@11d5960a", "'actions/checkout@v4'", "actions/checkout@" + "A" * 40,
                    "docker://alpine:3.20", "owner/repo/path@v1"):
            with self.subTest(ref=ref):
                self.fx.write(".github/workflows/x.yml", f"jobs:\n  a:\n    steps:\n      - uses: {ref}\n")
                self.assertOnly("ACTION-PIN")

    def test_sec_d_11_a_composite_actions_steps_are_checked_too(self) -> None:
        self.fx.write(".github/actions/a/action.yml", "runs:\n  using: composite\n  steps:\n    - uses: actions/cache@v4\n")
        self.assertOnly("ACTION-PIN")

    def test_sec_d_11_a_commit_a_digest_or_a_local_action_passes(self) -> None:
        self.fx.write(".github/workflows/x.yml", "jobs:\n  a:\n    steps:\n"
                      "      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4\n"
                      "      - uses: ./.github/actions/pr-changes\n"
                      "      - uses: docker://alpine:3.20@sha256:" + "a" * 64 + "\n"
                      "  b:\n    uses: ./.github/workflows/y.yml\n")
        self.assertEqual(sc.check_actions(self.fx.root), [])


class TestSecD11ImageTagsAndHelm(SupplyChainCase):
    """SEC-D-11: a user-run store keeps an exact tag; a chart's third-party images carry a digest."""

    def user_run(self, ref: str) -> None:
        self.fx.write("deploy/docker-compose.yml", f"services:\n  db:\n    image: {ref}\n")
        path = self.fx.root / "contracts/supply-chain/image-pins.json"
        pins = json.loads(path.read_text(encoding="utf-8"))
        pins["userRunFiles"] = ["deploy/docker-compose.yml"]
        pins["tagOnly"].append({"ref": ref, "category": "user-run-service", "files": ["deploy/docker-compose.yml"]})
        path.write_text(json.dumps(pins), encoding="utf-8")

    def test_sec_d_11_a_floating_user_run_tag_fails(self) -> None:
        for ref in ("qdrant/qdrant:v1.15", "redis:7.4-bookworm", "redis:7", "mongo:latest", "nginx:stable-alpine",
                    "redis:7.4.x-bookworm"):
            with self.subTest(ref=ref):
                self.tearDown()
                self.setUp()
                self.user_run(ref)
                self.assertIn("is a floating tag", self.assertOnly("IMAGE-PIN")[0].message)

    def test_sec_d_11_an_exact_user_run_tag_passes(self) -> None:
        for ref in ("qdrant/qdrant:v1.15.5", "redis:7.4.12-bookworm", "nginx:1.27.5-alpine",
                    "searxng/searxng:2026.9.30-a9d990033", "quay.io/coreos/etcd:v3.5.17"):
            with self.subTest(ref=ref):
                self.tearDown()
                self.setUp()
                self.user_run(ref)
                self.assertEqual(sc.run_checks(self.fx.root), [])

    def test_sec_d_11_a_workflow_service_image_needs_a_digest(self) -> None:
        self.fx.write(".github/workflows/x.yml", "jobs:\n  a:\n    services:\n      redis:\n        image: redis:7.4-bookworm\n")
        self.assertIn("redis:7.4-bookworm is pinned by tag only", self.assertOnly("IMAGE-PIN")[0].message)

    def test_sec_d_11_an_image_a_build_copies_from_is_an_image(self) -> None:
        self.fx.write("svc/Dockerfile", "FROM scratch\nCOPY --from=node:22-slim /usr/local/bin/node /usr/local/bin/\n")
        self.assertIn("node:22-slim is pinned by tag only", self.assertOnly("IMAGE-PIN")[0].message)
        self.fx.write("svc/Dockerfile", "FROM node:22-slim@sha256:" + "a" * 64 + " AS n\nFROM scratch\nCOPY --from=n /x /x\n")
        self.assertEqual(sc.run_checks(self.fx.root), [])

    def test_sec_d_11_a_chart_third_party_image_needs_a_digest(self) -> None:
        cases = {
            'dind:\n  image: "docker:27-dind"\n': "docker:27-dind",
            "qdrant:\n  image:\n    repository: qdrant/qdrant\n    tag: v1.15-unprivileged\n": "qdrant/qdrant:v1.15-unprivileged",
            'image:\n  registry: docker.io\n  repository: bitnami/redis\n  tag: latest\n  digest: ""\n': "bitnami/redis:latest",
            "image:\n  repository: mongo\n  tag: 8.0.17\n  digest: sha256:abc\n": "mongo:8.0.17",
        }
        for values, ref in cases.items():
            with self.subTest(ref=ref):
                self.fx.write("deployment/helm/chart/values.yaml", values)
                self.assertIn(f"{ref} is a third-party image", self.assertOnly("IMAGE-PIN")[0].message)

    def test_sec_d_11_a_pinned_chart_and_its_own_image_pass(self) -> None:
        self.fx.write("deployment/helm/chart/values.yaml",
                      'image:\n  repository: pipeshubai/pipeshub-ai\n  tag: ""\n  digest: ""\n'
                      'dind:\n  image: "docker:27.5.1-dind@sha256:' + "a" * 64 + '"\n'
                      "q:\n  image:\n    repository: qdrant/qdrant\n    tag: v1.15.5\n    digest: sha256:" + "b" * 64 + "\n"
                      'proxy:\n  image: ""\n')
        self.assertEqual(sc.check_helm_images(self.fx.root), [])

    def test_sec_d_04_a_chart_never_defaults_its_own_image_to_a_moving_tag(self) -> None:
        self.fx.write("deployment/helm/chart/values-cloud.yaml", 'image:\n  repository: pipeshubai/pipeshub-ai\n  tag: "latest"\n')
        self.assertIn("moves with every release", self.assertOnly("IMAGE-PIN")[0].message)
        self.fx.write("deployment/helm/chart/values-cloud.yaml", "")
        self.fx.write("deployment/helm/chart/values-local.yaml", 'image:\n  repository: pipeshubai/pipeshub-ai\n  tag: "latest"\n')
        self.assertEqual(sc.check_helm_images(self.fx.root), [])


class TestInstalledMatchesTheLock(SupplyChainCase):
    """`installed` (the e2e lane's preflight): a site-packages directory holds exactly what runtime.lock pins."""

    def site(self, **versions: str) -> Path:
        root = self.fx.root / "site"
        for name, version in versions.items():
            info = root / f"{name}-{version}.dist-info"
            info.mkdir(parents=True)
            (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8")
        return root

    def test_a_matching_directory_passes(self) -> None:
        self.assertEqual(sc.check_installed(self.fx.root, self.site(requests="2.34.2", litellm="1.106.2")), [])

    def test_an_older_or_missing_package_is_named(self) -> None:
        findings = sc.check_installed(self.fx.root, self.site(requests="2.31.0"))
        self.assertEqual(sorted(f.message for f in findings), [
            "litellm==1.106.2 is not installed",
            "requests is 2.31.0, backend/python/requirements/runtime.lock pins 2.34.2",
        ])

    def test_a_pin_for_another_platform_is_not_required(self) -> None:
        self.fx.locks["runtime"] += "pywin32==311 ; sys_platform == 'win32' \\\n    --hash=sha256:" + H1 + "\n"
        self.fx.write_locks()
        self.assertEqual(sc.check_installed(self.fx.root, self.site(requests="2.34.2", litellm="1.106.2")), [])


class TestVendoredWheels(unittest.TestCase):
    """A wheel committed in the repository ([tool.uv.sources] path) is locked by its file's sha256 like any package."""

    def test_only_path_sources_that_name_a_wheel_count(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pxh-sc-") as d:
            root = Path(d)
            (root / sc.PY_DIR).mkdir(parents=True)
            (root / sc.PY_DIR / "pyproject.toml").write_text(textwrap.dedent("""\
                [tool.uv.sources]
                Vendored_Pkg = { path = "vendor/pkg/vendored_pkg-1.0-py3-none-any.whl" }
                per-platform = [
                    { path = "vendor/pp/per_platform-1.0-cp312-cp312-linux.whl", marker = "sys_platform == 'linux'" },
                    { path = "vendor/pp/per_platform-1.0-cp312-cp312-mac.whl", marker = "sys_platform == 'darwin'" },
                ]
                local-dir = { path = "../other" }
                from-git = { git = "https://example.invalid/x.git" }
                """), encoding="utf-8")
            py = root / sc.PY_DIR
            self.assertEqual(sc.vendored_wheels(root),
                             {"vendored-pkg": [py / "vendor/pkg/vendored_pkg-1.0-py3-none-any.whl"],
                              "per-platform": [py / "vendor/pp/per_platform-1.0-cp312-cp312-linux.whl",
                                               py / "vendor/pp/per_platform-1.0-cp312-cp312-mac.whl"]})

    def test_this_repository_locks_each_vendored_wheel_at_the_committed_file(self) -> None:
        # Offline guard: a wheel swapped without regenerating the locks fails here, not only at install time.
        locks, _ = sc.load_locks(REAL_REPO)
        for name, wheels in sc.vendored_wheels(REAL_REPO).items():
            digests = sorted(hashlib.sha256(w.read_bytes()).hexdigest() for w in wheels)
            pinned = False
            for lock_name in sc.HASHED_LOCKS:
                # A dev-only package is in dev.lock alone; each lock that pins it must pin every committed file.
                entries = [e for e in locks[lock_name].entries if e.key == name]
                if entries:
                    pinned = True
                    self.assertEqual(sorted({h for e in entries for h in e.hashes}), digests,
                                     f"{lock_name}.lock pins {name} by other hashes")
            self.assertTrue(pinned, f"{name} is in no lock")

    def test_one_package_s_wheels_must_be_one_version(self) -> None:
        for mac_version, refused in (("2.0", True), ("1.0.0", False)):  # 1.0.0 is the same release as 1.0 (PEP 440)
            with self.subTest(mac_version=mac_version), tempfile.TemporaryDirectory(prefix="pxh-sc-") as d:
                root = Path(d)
                (root / sc.PY_DIR).mkdir(parents=True)
                (root / sc.PY_DIR / "pyproject.toml").write_text(textwrap.dedent(f"""\
                    [tool.uv.sources]
                    per-platform = [
                        {{ path = "vendor/pp/per_platform-1.0-cp312-cp312-linux.whl", marker = "sys_platform == 'linux'" }},
                        {{ path = "vendor/pp/per_platform-{mac_version}-cp312-cp312-mac.whl", marker = "sys_platform == 'darwin'" }},
                    ]
                    """), encoding="utf-8")
                if refused:
                    with self.assertRaisesRegex(SystemExit, "one version"):
                        sc.vendored_wheels(root)
                else:
                    self.assertEqual(len(sc.vendored_wheels(root)["per-platform"]), 2)


class TestThisRepository(unittest.TestCase):
    """The rules hold on the repository as committed."""

    def test_sec_sc_07_to_11_this_repository_passes_every_rule(self) -> None:
        findings = sc.run_checks(REAL_REPO)
        self.assertEqual(findings, [], "\n".join(map(str, findings)))

    def test_every_image_copies_npm_from_a_stage_that_replaced_its_bundled_tar(self) -> None:
        # CVE-2026-140242: npm's bundled tar is swapped in the node-runtime stage, so each image that copies npm
        # from it (and the root Dockerfile, which copies npm again over the base) gets the fixed copy, and the stage
        # proves npm still packs and installs with it.
        copy = "COPY --from=node-runtime /usr/local/lib/node_modules/npm "
        dockerfiles = [p for p in sc._walk(REAL_REPO, pattern=re.compile(r"^Dockerfile"), skip_top=("docs",))
                       if copy in p.read_text(encoding="utf-8")]
        self.assertGreaterEqual(len(dockerfiles), 3)
        for path in dockerfiles:
            text = path.read_text(encoding="utf-8")
            stage = re.search(r"^FROM [^\n]* AS node-runtime\n(.*?)(?=^FROM )", text, re.M | re.S)
            self.assertIsNotNone(stage, path)
            # Instructions only: the commands must run, not appear in a comment.
            run = "\n".join(line for line in stage.group(1).splitlines() if not line.lstrip().startswith("#"))
            self.assertIn("npm pack --silent tar@7.5.24", run, path)
            self.assertIn("node_modules/npm/node_modules/tar", run, path)
            self.assertIn("npm ci --ignore-scripts --offline", run, path)

    def test_sec_sc_07_the_runtime_lock_keeps_the_existing_pins(self) -> None:
        locks, _ = sc.load_locks(REAL_REPO)
        runtime = {(e.key, e.version) for e in locks["runtime"].entries}
        # WP-106: main's opik 2.2.119 caps litellm below 1.106 and main moved torch to 2.13.0 (#4868, #4889).
        # litellm 1.105.x declares filelock<4.0 and filelock is only fixed from 4.3.0: the one [tool.uv] override (below)
        # keeps both.
        self.assertIn(("litellm", "1.105.7"), runtime)
        self.assertIn(("filelock", "4.3.0"), runtime)
        self.assertIn(("torch", "2.13.0+cpu"), runtime)
        # R15-SC-4: round 14's direct pin (WP-66's tokenizer) is the version the lock installs.
        self.assertIn(("tiktoken", "0.14.0"), runtime)
        # Fixed releases: oauthlib 4.0.1 (CVE-2026-49272), pyasn1 0.6.5 (CVE-2026-119194..119197).
        versions = dict(runtime)
        self.assertGreaterEqual(tuple(map(int, versions["oauthlib"].split("."))), (4, 0, 1))
        self.assertGreaterEqual(tuple(map(int, versions["pyasn1"].split("."))), (0, 6, 5))
        self.assertFalse([k for k, _ in runtime if k.startswith("nvidia-")], "no CUDA libraries in the lock")

    def test_sec_sc_07_filelock_is_the_only_override(self) -> None:
        # An override drops a dependency's own requirement on that package, so the list stays this one documented
        # entry: litellm 1.104 to 1.105.x declare filelock<4.0, every filelock advisory is fixed only in 4.3.0, and
        # litellm's FileLock(path, timeout=..., mode=...) and Timeout calls work unchanged on 4.x. integration-tests
        # installs the backend and uv applies only the root project's overrides, so it carries the same one.
        for rel in ("backend/python/pyproject.toml", "integration-tests/pyproject.toml"):
            with self.subTest(rel):
                manifest = tomllib.loads((REAL_REPO / rel).read_text(encoding="utf-8"))
                self.assertEqual(manifest["tool"]["uv"].get("override-dependencies"), ["filelock>=4.3.0"])


if __name__ == "__main__":
    unittest.main()
