"""Run: python3 -m unittest discover -s scripts -p 'test_release_artifacts.py'

The release pipeline: scripts/release_artifacts.py, scripts/release_offline_bundle.sh and the scripts inside
release-publish.yml and base-images.yml, run here with stand-ins for the registry, GitHub and the Docker daemon.
`helm` and `docker compose` (no daemon) are the real ones; the tests that need them are skipped without them,
except in CI.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import release_artifacts as release  # noqa: E402

COMPOSE_DIR = ROOT / "deployment" / "docker-compose"
D1, D2, D3 = ("sha256:" + c * 64 for c in "123")
REVIEWED = {"protection_rules": [{"type": "required_reviewers", "reviewers": [{"type": "Team"}]}]}


def refs(*named: tuple[str, str], total: int | None = None) -> dict[str, Any]:
    """The refs an environment accepts, as GitHub lists them."""
    return {"total_count": len(named) if total is None else total,
            "branch_policies": [{"type": kind, "name": name} for kind, name in named]}


RELEASE_REFS = refs(("tag", "v*"), ("branch", "main"), ("branch", "release/*"))
TAGS_ONLY = refs(("tag", "v*"))
RULED = [{"target": "tag", "enforcement": "active",
          "conditions": {"ref_name": {"include": ["refs/tags/v*", "refs/tags/v*/**/*"], "exclude": []}},
          "rules": [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}]}]
PREPARE = "release-prepare.yml"
HELM = shutil.which("helm")
DOCKER = shutil.which("docker")


def need(tool: str | None, what: str) -> None:
    if tool is None or (what == "docker compose" and subprocess.run([tool, "compose", "version"], capture_output=True).returncode):
        if os.environ.get("CI"):
            raise AssertionError(f"{what} is missing in CI")
        raise unittest.SkipTest(f"needs {what}")


SCANS = ("scan", "scan-sandbox", "scan-stores")


def jobs(workflow: str) -> dict[str, Any]:
    return yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))["jobs"]


def step_script(workflow: str, job: str, name: str) -> str:
    (step,) = [s for s in jobs(workflow)[job]["steps"] if s.get("name") == name]
    return step["run"]


class Sandbox(unittest.TestCase):
    """A temporary directory with stand-in commands first on PATH."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.log = self.dir / "log"
        self.log.write_text("")

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f'#!/usr/bin/env bash\necho "{name} $*" >> "$STUB_LOG"\n{body}\n')
        path.chmod(0o755)

    def bash(self, script: str, cwd: Path = ROOT, **env: str) -> subprocess.CompletedProcess[str]:
        output = self.dir / "output"
        output.write_text("")
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "STUB_LOG": str(self.log),
               "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(self.dir / "summary"),
               "RUNNER_TEMP": str(self.dir), **env}
        return subprocess.run(["bash", "-e", "-c", script], cwd=cwd, env=env, capture_output=True, text=True, timeout=120)

    def outputs(self) -> str:
        return (self.dir / "output").read_text()

    def calls(self) -> str:
        return self.log.read_text()


class Preflight(Sandbox):
    def problems(self, **kw: Any) -> list[str]:
        args = {"version": "1.4.0", "promote": True, "ref_type": "tag", "ref_name": "v1.4.0", "signing": "keyless",
                "environment": REVIEWED, "rulesets": RULED, **kw}
        return release.preflight(**args)

    def test_a_signed_reviewed_stable_release_passes(self) -> None:
        self.assertEqual(self.problems(), [])
        self.assertEqual(self.problems(signing="key", repository="o/r"), [])

    def test_a_stable_release_that_would_not_be_signed_is_refused(self) -> None:
        for kw in ({"signing": ""}, {"signing": "on"}, {"ref_type": "branch", "ref_name": "main"},
                   {"ref_name": "v1.3.0"}):
            with self.subTest(kw=kw):
                self.assertTrue(self.problems(**kw))

    def test_releases_of_this_repository_are_keyless_only(self) -> None:
        # Installers already released verify keyless, so they would refuse a release signed with a key.
        for repository in ("pipeshub-ai/pipeshub-ai", ""):
            for version in ("1.4.0", "1.4.0-rc.1"):
                with self.subTest(repository=repository, version=version):
                    problems = self.problems(signing="key", repository=repository, version=version,
                                             ref_name=f"v{version}")
                    self.assertIn("signed both ways", " ".join(problems))
        self.assertEqual(self.problems(signing="keyless", repository="pipeshub-ai/pipeshub-ai"), [])
        done = self.signing_step(self.tagged_tree("1.4.0", "1.4.0"), signing="key",
                                 repository="pipeshub-ai/pipeshub-ai")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("signed both ways", done.stdout)

    def test_an_environment_without_a_reviewer_is_refused(self) -> None:
        for environment in (None, {"message": "Not Found"}, {"protection_rules": []},
                            {"protection_rules": [{"type": "wait_timer"}]},
                            {"protection_rules": [{"type": "required_reviewers", "reviewers": []}]}):
            with self.subTest(environment=environment):
                self.assertTrue(self.problems(environment=environment))
                self.assertTrue(self.problems(environment=environment, version="1.4.0-rc.1", ref_name="v1.4.0-rc.1"))

    def test_prereleases_and_rehearsals_need_no_signing(self) -> None:
        self.assertEqual(self.problems(version="1.4.0-rc.1", ref_name="v1.4.0-rc.1", signing=""), [])
        # Unsigned, a tag run still publishes, and `approve` is all that asks a person.
        self.assertTrue(self.problems(version="1.4.0-rc.1", ref_name="v1.4.0-rc.1", signing="", environment=None))
        self.assertEqual(self.problems(promote=False, ref_type="branch", ref_name="main", environment=None), [])

    def test_nothing_is_signed_without_a_rule_on_who_may_create_release_tags(self) -> None:
        def without(**change: Any) -> list[dict[str, Any]]:
            return [{**RULED[0], **change}]

        include = lambda *patterns, exclude=(): {"ref_name": {"include": list(patterns), "exclude": list(exclude)}}
        for rulesets in (None, [], {"message": "Not Found"}, without(target="branch"), without(enforcement="evaluate"),
                         without(enforcement="disabled"), without(rules=[{"type": "creation"}]),
                         without(rules=[{"type": "update"}, {"type": "deletion"}]),
                         without(conditions=include("refs/tags/v*")),
                         without(conditions=include("refs/tags/release-*")),
                         without(conditions=include("~ALL", exclude=["refs/tags/v9*"]))):
            for version in ("1.4.0", "1.4.0-rc.1"):
                with self.subTest(rulesets=rulesets, version=version):
                    problems = self.problems(rulesets=rulesets, version=version, ref_name=f"v{version}")
                    self.assertTrue(any("tag ruleset" in problem for problem in problems), problems)
        self.assertEqual(self.problems(rulesets=without(conditions=include("~ALL"))), [])
        # A run that signs nothing needs no rule.
        self.assertEqual(self.problems(rulesets=None, promote=False, ref_type="branch", ref_name="main"), [])

    def test_the_checklist_names_the_rule_the_release_looks_for(self) -> None:
        text = (ROOT / "docs" / "agent-harness-v2" / "RELEASE-CHECKLIST.md").read_text(encoding="utf-8")
        for words in (*(f"`{pattern.removeprefix('refs/tags/')}`" for pattern in release.TAG_PATTERNS),
                      "Restrict creations", "Restrict updates", "Bypass list"):
            self.assertIn(words, text)
        self.assertLess(text.index("Restrict creations"), text.index("`RELEASE_SIGNING=keyless`"))

    def test_a_run_that_signs_runs_from_the_versions_own_tag(self) -> None:
        for kw in ({"version": "1.5.0-rc.1"}, {"version": "1.5.0", "promote": False},
                   {"version": "1.4.0-rc.1", "promote": False}):
            with self.subTest(kw=kw):
                self.assertTrue(self.problems(**kw))
        self.assertEqual(self.problems(promote=False), [])

    def tagged_tree(self, version: str, app_version: str) -> Path:
        """A tree holding the release script and a chart with these two versions."""
        tree = self.dir / "tree"
        (tree / "scripts").mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "scripts" / "release_artifacts.py", tree / "scripts")
        (tree / release.CHART).mkdir(parents=True, exist_ok=True)
        chart = (ROOT / release.CHART / "Chart.yaml").read_text(encoding="utf-8")
        chart = re.sub(r"(?m)^version: .*", f"version: {version}", chart)
        chart = re.sub(r"(?m)^appVersion: .*", f'appVersion: "{app_version}"', chart)
        (tree / release.CHART / "Chart.yaml").write_text(chart, encoding="utf-8")
        return tree

    def test_the_chart_in_the_tagged_tree_names_the_release(self) -> None:
        for version in ("1.4.0", "1.4.0-rc.1", "1.3.1"):
            self.assertEqual(release.chart_version_problems(version, self.tagged_tree(version, version)), [])
        self.assertEqual(release.chart_version_problems("1.4.0-rc.2", self.tagged_tree("1.4.0", "1.4.0")), [], "prepared once, for the release")
        self.assertTrue(release.chart_version_problems("1.4.0-rc.2", self.tagged_tree("1.4.0-rc.1", "1.4.0-rc.1")))
        for chart, app, wrong in (("0.2.1", "1.4.0", "version is '0.2.1'"), ("1.4.0", "1.0.0", "appVersion is '1.0.0'"),
                                  ("1.4.0-rc.1", "1.4.0-rc.1", "appVersion is '1.4.0-rc.1'")):
            with self.subTest(chart=chart, app=app):
                problems = release.chart_version_problems("1.4.0", self.tagged_tree(chart, app))
                self.assertIn(wrong, " ".join(problems))
                self.assertIn("release-prepare", " ".join(problems))

    def signing_step(self, tree: Path, rulesets: list[dict[str, Any]] | None = RULED, environment: bool = True,
                     ref_type: str = "tag", signing: str = "keyless",
                     repository: str = "o/r", publishing: Any = REVIEWED, accepts: Any = RELEASE_REFS, build: Any = TAGS_ONLY,
                     token_outside: str = "false") -> subprocess.CompletedProcess[str]:
        found = json.dumps(REVIEWED if environment else {"message": "Not Found"})
        listed = "\n".join(str(n) for n in range(len(rulesets or [])))
        for n, ruleset in enumerate(rulesets or []):
            (self.dir / f"ruleset-{n}.json").write_text(json.dumps(ruleset))
        self.stub("gh", f"""case "$2" in
  */environments/release-build/deployment-branch-policies*) echo '{json.dumps(build)}' ;;
  */environments/dockerhub-publish/deployment-branch-policies*) echo '{json.dumps(accepts)}' ;;
  */environments/dockerhub-publish) echo '{json.dumps(publishing)}' ;;
  */environments/*) echo '{found}'; exit {0 if environment else 1} ;;
  *'/rulesets?'*) {f"printf '%s\\n' {listed.replace(chr(10), ' ')}" if rulesets else ('true' if rulesets == [] else 'exit 1')} ;;
  */rulesets/*) cat "{self.dir}/ruleset-${{2##*/}}.json" ;;
esac""")
        return self.bash(step_script("release-publish.yml", "preflight", "Release signing is ready"), cwd=tree,
                         VERSION="1.4.0", PROMOTE="true", REF_TYPE=ref_type, REF_NAME="v1.4.0", SIGNING=signing,
                         GITHUB_REPOSITORY=repository, ENVIRONMENT_JSON=str(self.dir / "environment.json"),
                         TAG_RULESETS_JSON=str(self.dir / "rulesets.json"),
                         PUBLISH_ENVIRONMENT_JSON=str(self.dir / "publishing.json"),
                         PUBLISH_REFS_JSON=str(self.dir / "publishing-refs.json"),
                         BUILD_REFS_JSON=str(self.dir / "build-refs.json"), HUB_TOKEN_OUTSIDE=token_outside)

    def test_no_run_gets_the_push_token_without_a_tag_or_a_reviewer(self) -> None:
        tree = self.tagged_tree("1.4.0", "1.4.0")
        tags = ("tag", "v*")
        refused = [({"publishing": p}, "dockerhub-publish") for p in ({"message": "Not Found"}, {"protection_rules": []})]
        refused += [({"accepts": a}, "dockerhub-publish") for a in (
            {"message": "Not Found"}, refs(), refs(("branch", "main")), refs(tags, ("branch", "*")), refs(tags, ("tag", "*")),
            refs(tags, ("branch", "v*")), refs(tags, total=2))]
        refused += [({"build": b}, "release-build") for b in (
            {"message": "Not Found"}, refs(), RELEASE_REFS, refs(tags, ("branch", "main")), refs(tags, ("tag", "*")), refs(tags, total=2))]
        for kw, words in (*refused, ({"token_outside": "true"}, "DOCKERHUB_TOKEN"), ({"token_outside": ""}, "DOCKERHUB_TOKEN")):
            for ref_type in ("tag", "branch"):
                with self.subTest(kw=kw, ref_type=ref_type):
                    done = self.signing_step(tree, ref_type=ref_type, **kw)
                    self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                    self.assertIn(words, done.stdout)

    def test_each_job_with_the_push_token_is_in_its_environment(self) -> None:
        release_jobs = jobs("release-publish.yml")
        build = "${{ github.event_name == 'push' && 'release-build' || 'dockerhub-publish' }}"
        # A fork that signs with a key keeps it in release-signing, behind the reviewers.
        # A partial re-run keeps the result of `approve`, so from the second attempt on the reviewers are asked by the jobs themselves.
        sign = ("${{ github.ref_type != 'tag' && 'release-rehearsal' || (vars.RELEASE_SIGNING == 'key' || github.run_attempt != '1') "
                "&& 'release-signing' || 'release-build' }}")
        promote = "${{ github.event_name == 'push' && github.run_attempt == '1' && 'release-build' || 'dockerhub-publish' }}"
        after = "${{ vars.RELEASE_SIGNING == 'key' && 'release-signing' || 'release-build' }}"
        # The preflight only asks whether the token is set where it must not be.
        holders = {name for name, job in release_jobs.items() if "secrets.DOCKERHUB_TOKEN }}" in str(job)}
        self.assertEqual({name: release_jobs[name].get("environment") for name in holders}, {
            "build": build, "build-sandbox": build, "build-stores": build, "promote": promote, "sign": sign,
            "mirror-ghcr": "release-build", "chart": after, "offline-bundle": after})
        # Another workflow on a tagged commit would give the token to whoever can start it from the tag.
        self.assertEqual([p.name for p in sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
                          if re.search(r"release-build\b|DOCKERHUB_TOKEN", p.read_text(encoding="utf-8"), re.I)], ["release-publish.yml"])

    def test_nothing_is_signed_or_published_before_the_approval(self) -> None:
        release_jobs = jobs("release-publish.yml")
        approve = release_jobs["approve"]
        self.assertEqual(approve["environment"], "${{ github.ref_type == 'tag' && 'release-signing' || 'release-rehearsal' }}")
        # After the preflight, which has checked that the environment has a reviewer; GitHub creates a missing one without.
        self.assertIn("preflight", approve["needs"])
        self.assertNotIn("continue-on-error", approve)
        self.assertNotIn("if", approve)
        for name in ("sign", "promote"):
            self.assertIn("approve", release_jobs[name]["needs"], name)
            self.assertNotIn("if", release_jobs[name], name)
        # The builds go on meanwhile.
        for name in ("build", "build-sandbox", "build-stores", "verify", "security"):
            self.assertNotIn("approve", release_jobs[name]["needs"], name)
        for name in ("mirror-ghcr", "chart", "offline-bundle"):
            job = release_jobs[name]
            self.assertLessEqual({"sign", "promote"}, set(job["needs"]), name)
            self.assertIn("needs.promote.outputs.published == 'true'", job["if"], name)
            self.assertNotRegex(job["if"], r"always\(\)|cancelled\(\)|failure\(\)", name)

    def test_a_run_whose_tag_has_moved_signs_and_publishes_nothing(self) -> None:
        release_jobs = jobs("release-publish.yml")
        step = release_jobs["sign"]["steps"][0]
        self.assertEqual((step["name"], step["if"]), ("The tag still names this commit", "github.ref_type == 'tag'"))
        self.assertNotIn("continue-on-error", step)
        # The chart never replaces a published version, and the GHCR copy reads Docker Hub again before it copies.
        for name in ("promote", "publish-digests", "offline-bundle"):
            self.assertEqual(release_jobs[name]["steps"][0], step, name)
        for answer, code in (("echo aaa", 0), ("echo bbb", 1), ("echo nothing", 1), ("exit 1", 1), ("true", 1)):
            with self.subTest(answer=answer):
                self.stub("gh", f"""case "$4" in *'owner:"o",name:"r"'*'"refs/tags/v1.4.0^{{commit}}"'*) ;; *) exit 9 ;; esac\n{answer}""")
                done = self.bash(step["run"], GITHUB_REPOSITORY="o/r", GITHUB_REF_NAME="v1.4.0", GITHUB_SHA="aaa")
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)

    def test_the_workflow_step_fails_closed(self) -> None:
        tree = self.tagged_tree("1.4.0", "1.4.0")
        done = self.signing_step(tree)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        other = {**RULED[0], "conditions": {"ref_name": {"include": ["refs/tags/x*"], "exclude": []}}}
        done = self.signing_step(tree, rulesets=[other, *RULED])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        for kw, words in (({"environment": False}, "release-signing"), ({"rulesets": []}, "tag ruleset"),
                          ({"rulesets": [], "signing": ""}, "tag ruleset"),
                          ({"rulesets": None}, "tag ruleset"), ({"rulesets": [other]}, "tag ruleset")):
            with self.subTest(kw=kw):
                done = self.signing_step(tree, **kw)
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(words, done.stdout)

    def test_the_workflow_step_refuses_a_tag_whose_chart_names_another_release(self) -> None:
        done = self.signing_step(self.tagged_tree("1.3.0", "1.3.0"), signing="")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("Chart.yaml does not match", done.stdout)
        # A rehearsal from a branch publishes no chart, and the branch still names the last release.
        done = self.signing_step(self.tagged_tree("1.3.0", "1.3.0"), ref_type="branch", signing="")
        self.assertNotIn("Chart.yaml", done.stdout)

    def test_no_image_is_built_before_the_preflight(self) -> None:
        release_jobs = jobs("release-publish.yml")
        for name in ("build", "build-sandbox", "build-stores"):
            self.assertIn("preflight", release_jobs[name]["needs"], name)


class ReleaseNotes(Sandbox):
    def test_the_section_has_to_be_there_and_say_something(self) -> None:
        for notes, found in (
                ("## Deployment changes\nNone\n", True),
                ("# 1.4.0\n### Deployment Changes:\n- new variable X\n## Fixes\n- y\n", True),
                ("## Deployment changes\n### Migrations\nOne, a minute of downtime\n", True),
                ("## Deployment changes\n\n## Fixes\n- y\n", False),
                ("## Deployment changes\n<!-- say None if none -->\n", False),
                ("```\n## Deployment changes\nNone\n```\n", False),
                ("Deployment changes: none\n", False),
                *((f"## Deployment changes\n{empty}\n", False) for empty in (
                    "---", "-", "...", "<br>", "TODO", "- [ ] ", "- TBD.", "[//]: # (none)", "<!-- not closed\nNone",
                    "\u200b", "|---|---|")),
                ("## Deployment changes\n- [x] None\n", True),
                ("## Deployment changes\nTODO list removed; run migration 0042\n", True),
                ("", False)):
            with self.subTest(notes=notes):
                self.assertEqual(release.has_deployment_changes(notes), found)

    def step(self, version: str, promote: str, gh: str) -> subprocess.CompletedProcess[str]:
        self.stub("gh", gh)
        return self.bash(step_script("release-publish.yml", "preflight", "The release notes name the deployment changes"),
                         VERSION=version, PROMOTE=promote, GITHUB_REPOSITORY="o/r")

    def test_a_stable_release_fails_without_it_and_a_prerelease_warns(self) -> None:
        written = "printf '## Deployment changes\\nNone\\n'"
        self.assertEqual(self.step("1.4.0", "true", written).returncode, 0)
        for gh in ("echo '## Fixes'", "echo 'release not found' >&2; exit 1"):
            with self.subTest(gh=gh):
                done = self.step("1.4.0", "true", gh)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn("::error::", done.stdout)
                for version, promote in (("1.4.0-rc.1", "true"), ("1.4.0", "false")):
                    done = self.step(version, promote, gh)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertIn("::warning::", done.stdout)


class NothingUnsignedMovesLatest(Sandbox):
    def test_the_sign_job_fails_a_stable_release_with_signing_off(self) -> None:
        script = step_script("release-publish.yml", "sign", "Is signing on for this run")
        for version, promote, mode, ref, code, on in (
                ("1.4.0", "true", "", "tag", 1, None), ("1.4.0", "true", "keyless", "branch", 1, None),
                ("1.4.0", "true", "keyless", "tag", 0, "on=true"), ("1.4.0-rc.1", "true", "", "tag", 0, "on=false"),
                ("1.4.0", "false", "", "branch", 0, "on=false")):
            with self.subTest(version=version, promote=promote, mode=mode, ref=ref):
                done = self.bash(script, VERSION=version, PROMOTE=promote, MODE=mode, REF_TYPE=ref)
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                if on:
                    self.assertIn(on, self.outputs())

    def candidates(self, **digest: str) -> None:
        folder = self.dir / "candidates"
        folder.mkdir(exist_ok=True)
        for name, repo in (("app", "app"), ("app-slim", "app"), ("sandbox", "sandbox"), ("migrate", "migrate"),
                           ("postgres-17", "postgres"), ("postgres-18", "postgres")):
            (folder / f"{name}.ref").write_text(f"r/{repo}@{digest.get(name.replace('-', '_'), D1)}\n")

    def signed_check(self, signed: list[str]) -> subprocess.CompletedProcess[str]:
        self.candidates()
        (self.dir / "digests" / "a").mkdir(parents=True, exist_ok=True)
        (self.dir / "digests" / "a" / "digest.txt").write_text("".join(f"{line}\n" for line in signed))
        return self.bash(step_script("release-publish.yml", "promote", "Every image of a stable release was signed"),
                         VERSION="1.4.0", PG_REV="8", IMAGE="r/app", SANDBOX_IMAGE="r/sandbox",
                         MIGRATE_IMAGE="r/migrate", POSTGRES_IMAGE="r/postgres")

    def test_promote_refuses_an_image_this_run_did_not_sign(self) -> None:
        signed = [f"r/{name}:1.4.0{suffix}@{D1}" for name in ("app", "sandbox") for suffix in ("", "-slim")]
        signed += [f"r/migrate:1.4.0@{D1}", f"r/postgres:17-8@{D1}", f"r/postgres:18-8@{D1}"]
        self.assertEqual(self.signed_check(signed).returncode, 0)
        for missing in signed:
            with self.subTest(missing=missing):
                done = self.signed_check([line for line in signed if line != missing])
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)

    def test_every_tag_moved_to_is_of_a_scanned_and_signed_image(self) -> None:
        release_jobs = jobs("release-publish.yml")
        signed = {(m["repo"], m.get("prefix", "")) for m in release_jobs["sign"]["strategy"]["matrix"]["include"]}
        for repo in ("pipeshub-ai", "pipeshub-sandbox", "pipeshub-migrate"):
            self.assertIn((f"pipeshubai/{repo}", ""), signed)
        self.assertLessEqual({("pipeshubai/postgres", "17-"), ("pipeshubai/postgres", "18-")}, signed)
        self.assertEqual(sorted(jobs("release-scan.yml")["scan"]["strategy"]["matrix"]["arch"]), ["amd64", "arm64"])
        # Each build is scanned as soon as it ends, and every image it makes is on its scan's list.
        for scan, build, images in (("scan", "build", {"app", "app-slim"}), ("scan-sandbox", "build-sandbox", {"sandbox"}),
                                    ("scan-stores", "build-stores", {"migrate", "postgres-18", "postgres-17"})):
            self.assertEqual(release_jobs[scan]["uses"], "./.github/workflows/release-scan.yml")
            self.assertEqual(release_jobs[scan]["needs"], build)
            self.assertNotIn("if", release_jobs[scan])
            self.assertEqual(set(json.loads(release_jobs[scan]["with"]["images"])), images)
        for job in ("sign", "promote"):
            self.assertLessEqual({"preflight", "verify", "verify-stores", "security", *SCANS},
                                 set(release_jobs[job]["needs"]), job)


    def publish(self, registry: dict[str, str], signed: bool = True) -> subprocess.CompletedProcess[str]:
        """The promote step of a stable release over a registry holding `registry` (tag -> digest)."""
        self.candidates(app=D2, app_slim=D2, sandbox=D2, migrate=D2)
        record = self.dir / "digests" / "a"
        record.mkdir(parents=True, exist_ok=True)
        lines = [f"r/postgres:{major}-8@{D1}" for major in (17, 18)] if signed else []
        (record / "digest.txt").write_text("".join(f"{line}\n" for line in lines))
        state = "".join(f'  {ref}) echo {digest} ;;\n' for ref, digest in registry.items())
        self.stub("crane", f"""[ "$1" = digest ] || exit 0
case "$2" in
{state}  *) echo MANIFEST_UNKNOWN >&2; exit 1 ;;
esac""")
        self.stub("curl", "echo '{}'")
        return self.bash(step_script("release-publish.yml", "promote", "Point release tags at the verified images"),
                         VERSION="1.4.0", PROMOTE="true", PG_REV="8", IMAGE="r/app", SANDBOX_IMAGE="r/sandbox",
                         MIGRATE_IMAGE="r/migrate", POSTGRES_IMAGE="r/postgres", HUB_USERNAME="u", HUB_TOKEN="t")

    def test_tags_are_copied_from_the_recorded_digests(self) -> None:
        done = self.publish({})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"crane copy r/app@{D2} r/app:latest", self.calls())
        self.assertIn(f"crane copy r/postgres@{D1} r/postgres:18-8", self.calls())
        self.assertNotIn("-rc.", self.calls())

    def test_another_image_under_a_postgres_revision_stops_before_any_copy(self) -> None:
        done = self.publish({"r/postgres:18-8": D3})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertNotIn("crane copy", self.calls())

    def test_an_unsigned_run_publishes_no_postgres_revision(self) -> None:
        done = self.publish({}, signed=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("r/postgres:", "".join(l for l in self.calls().splitlines(True) if l.startswith("crane copy")))

    def mirrored(self, tag_digest: str, verifies: bool = True) -> subprocess.CompletedProcess[str]:
        record = self.dir / "digests" / "a"
        record.mkdir(parents=True, exist_ok=True)
        lines = [f"r/{n}:1.4.0-rc.1{s}@{D1}" for n in ("app", "sandbox") for s in ("", "-slim")]
        lines += [f"r/migrate:1.4.0-rc.1@{D1}", f"r/postgres:17-8@{D1}", f"r/postgres:18-8@{D1}"]
        (record / "digest.txt").write_text("".join(f"{line}\n" for line in lines))
        self.stub("crane", f'[ "$1" != digest ] || echo {tag_digest}')
        self.stub("cosign", "true" if verifies else "exit 1")
        return self.bash(step_script("release-publish.yml", "mirror-ghcr", "Copy the published tags by digest"),
                         VERSION="1.4.0-rc.1", PG_REV="8", MODE="keyless", IMAGE="r/app", SANDBOX_IMAGE="r/sandbox",
                         MIGRATE_IMAGE="r/migrate", POSTGRES_IMAGE="r/postgres")

    def test_only_a_signed_and_verified_digest_is_mirrored(self) -> None:
        done = self.mirrored(D1)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertLess(self.calls().index("cosign verify r/app@"), self.calls().index("crane copy"))
        for kw in ({"tag_digest": D2}, {"tag_digest": D1, "verifies": False}):
            with self.subTest(kw=kw):
                self.log.write_text("")
                self.assertEqual(self.mirrored(**kw).returncode, 1)
                self.assertNotIn("crane copy", self.calls())

    def test_no_job_or_step_can_publish_past_a_failed_gate(self) -> None:
        release_jobs = jobs("release-publish.yml")
        promote = release_jobs["promote"]
        self.assertNotIn("if", promote)
        self.assertLessEqual({"preflight", "verify", "verify-stores", "security", *SCANS, "sign"}, set(promote["needs"]))
        conditions = {s.get("name"): s.get("if") for s in promote["steps"]}
        self.assertEqual(conditions["Every image of a stable release was signed"],
                         "needs.resolve.outputs.promote == 'true' && !contains(needs.resolve.outputs.version, '-')")
        self.assertIsNone(conditions["Point release tags at the verified images"])
        for name, job in release_jobs.items():
            self.assertNotRegex(str(job.get("if", "")), r"always\(|failure\(|cancelled\(", name)
        for name in ("mirror-ghcr", "chart", "offline-bundle", "publish-digests"):
            self.assertIn("promote", release_jobs[name]["needs"], name)

    def test_only_the_whole_version_is_accepted(self) -> None:
        script = step_script("release-publish.yml", "resolve", None)
        for version, code in (("1.4.0", 0), ("1.4.0-rc.1", 0), ("1.3.0\nx=y", 1), ("x\n1.3.0", 1), ("1.3", 1)):
            with self.subTest(version=version):
                done = self.bash(script, INPUT_VERSION=version, INPUT_PROMOTE="false",
                                 GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ID="7")
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)


class PublishedSet(Sandbox):
    """What this run published is decided once, in promote, from what the release tags hold afterwards."""

    VERSION_TAGS = tuple(f"r/{repo}:1.4.0-rc.1{suffix}" for repo in ("app", "sandbox", "migrate") for suffix in ("", "-slim"))

    def promoted(self, existing: dict[str, str] | None = None, *, promote: str = "false", version: str = "1.4.0-rc.1",
                 signed: bool = True, unreadable: str = "") -> subprocess.CompletedProcess[str]:
        """The promote job's two tag steps, over a registry that remembers what is copied into it."""
        folder = self.dir / "candidates"
        folder.mkdir(exist_ok=True)
        registry = self.dir / "registry"
        registry.mkdir(exist_ok=True)
        for tag, digest in (existing or {}).items():
            (registry / tag.replace("/", "_")).write_text(digest + "\n")
        records = []
        for name, repo in (("app", "app"), ("app-slim", "app"), ("sandbox", "sandbox"), ("migrate", "migrate"),
                           ("postgres-17", "postgres"), ("postgres-18", "postgres")):
            (folder / f"{name}.ref").write_text(f"r/{repo}@{D2}\n")
        for suffix in ("", "-slim"):
            records += [f"r/app:{version}{suffix}@{D2}", f"r/sandbox:{version}{suffix}@{D2}"]
        records += [f"r/migrate:{version}@{D2}", f"r/postgres:17-8@{D2}", f"r/postgres:18-8@{D2}"]
        (self.dir / "digests" / "a").mkdir(parents=True, exist_ok=True)
        (self.dir / "digests" / "a" / "digest.txt").write_text("".join(f"{line}\n" for line in records) if signed else "")
        self.stub("crane", f"""file() {{ printf '%s/%s' "{registry}" "${{1//\\//_}}"; }}
case "$1" in
  digest) [ "$2" != "{unreadable}" ] || {{ echo UNAUTHORIZED >&2; exit 1; }}
    cat "$(file "$2")" 2>/dev/null || {{ echo MANIFEST_UNKNOWN >&2; exit 1; }} ;;
  copy) shift; [ "$1" != --no-clobber ] || shift; printf '%s\\n' "${{1#*@}}" > "$(file "$2")" ;;
esac""")
        self.stub("curl", "echo '{}'")
        env = {"VERSION": version, "PROMOTE": promote, "PG_REV": "8", "IMAGE": "r/app", "SANDBOX_IMAGE": "r/sandbox",
               "MIGRATE_IMAGE": "r/migrate", "POSTGRES_IMAGE": "r/postgres", "HUB_USERNAME": "u", "HUB_TOKEN": "t"}
        done = self.bash(step_script("release-publish.yml", "promote", "Point release tags at the verified images"), **env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return self.bash(step_script("release-publish.yml", "promote", "Are the release tags the images this run signed"),
                         **env)

    def assert_published(self, done: subprocess.CompletedProcess[str], published: bool) -> None:
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.outputs(), f"published={str(published).lower()}\n", done.stdout)

    def test_tags_this_run_wrote_are_published(self) -> None:
        self.assert_published(self.promoted(), True)

    def test_tags_an_earlier_run_left_are_not_this_runs_publication(self) -> None:
        done = self.promoted(dict.fromkeys(self.VERSION_TAGS, D1))
        self.assert_published(done, False)
        self.assertIn("::warning::", done.stdout)
        self.assertNotIn("crane copy r/app", self.calls())

    def test_one_retained_tag_that_differs_is_enough(self) -> None:
        for other in self.VERSION_TAGS:
            with self.subTest(other=other):
                self.assert_published(self.promoted({**dict.fromkeys(self.VERSION_TAGS, D2), other: D1}), False)

    def test_retained_tags_that_hold_the_signed_images_are_published(self) -> None:
        self.assert_published(self.promoted(dict.fromkeys(self.VERSION_TAGS, D2)), True)

    def test_an_unsigned_run_publishes_nothing_further(self) -> None:
        self.assert_published(self.promoted(signed=False), False)

    def test_a_stable_rehearsal_publishes_nothing(self) -> None:
        done = self.promoted(version="1.4.0")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("published=true", self.outputs())

    def test_a_tag_that_cannot_be_read_stops_the_job(self) -> None:
        self.promoted()
        self.stub("crane", "echo UNAUTHORIZED >&2; exit 1")
        done = self.bash(step_script("release-publish.yml", "promote", "Are the release tags the images this run signed"),
                         VERSION="1.4.0-rc.1", PROMOTE="false", PG_REV="8", IMAGE="r/app", SANDBOX_IMAGE="r/sandbox",
                         MIGRATE_IMAGE="r/migrate", POSTGRES_IMAGE="r/postgres")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertNotIn("published=", self.outputs())

    def test_every_job_after_promote_publishes_only_what_promote_says_it_published(self) -> None:
        release_jobs = jobs("release-publish.yml")
        promote = release_jobs["promote"]
        self.assertEqual(promote["outputs"]["published"], "${{ steps.published.outputs.published }}")
        names = [step.get("name") for step in promote["steps"]]
        self.assertLess(names.index("Point release tags at the verified images"),
                        names.index("Are the release tags the images this run signed"))
        after = {name for name, job in release_jobs.items() if "promote" in job.get("needs", [])}
        self.assertLessEqual({"mirror-ghcr", "chart", "offline-bundle", "publish-digests"}, after)
        for name in after:
            condition = " ".join(str(release_jobs[name].get("if")).split())
            self.assertIn("&& needs.promote.outputs.published == 'true' &&", condition, name)


class GhcrMirror(Sandbox):
    def test_the_mirror_waits_in_the_same_queue_as_promote(self) -> None:
        release_jobs = jobs("release-publish.yml")
        expected = {"group": "release-publish-tags", "queue": "max", "cancel-in-progress": False}
        for name in ("promote", "mirror-ghcr"):
            self.assertEqual(release_jobs[name].get("concurrency"), expected, name)
        # A job that holds the group must not be waited for by one that needs the group to finish it.
        self.assertIn("promote", release_jobs["mirror-ghcr"]["needs"])

    def mirrored(self, latest: str) -> subprocess.CompletedProcess[str]:
        """The mirror of stable 1.4.0, with Docker Hub's rolling tags holding `latest`."""
        record = self.dir / "digests" / "a"
        record.mkdir(parents=True, exist_ok=True)
        lines = [f"r/{n}:1.4.0{s}@{D1}" for n in ("app", "sandbox") for s in ("", "-slim")]
        lines += [f"r/migrate:1.4.0@{D1}", f"r/postgres:17-8@{D1}", f"r/postgres:18-8@{D1}"]
        (record / "digest.txt").write_text("".join(f"{line}\n" for line in lines))
        self.stub("crane", f"""[ "$1" = digest ] || exit 0
case "$2" in *:latest|*:slim) echo {latest} ;; *) echo {D1} ;; esac""")
        self.stub("cosign", "true")
        return self.bash(step_script("release-publish.yml", "mirror-ghcr", "Copy the published tags by digest"),
                         VERSION="1.4.0", PG_REV="8", MODE="keyless", IMAGE="r/app", SANDBOX_IMAGE="r/sandbox",
                         MIGRATE_IMAGE="r/migrate", POSTGRES_IMAGE="r/postgres")

    def test_rolling_tags_follow_this_release_while_docker_hub_still_names_it(self) -> None:
        done = self.mirrored(D1)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"crane copy r/app@{D1} ghcr.io/pipeshub-ai/pipeshub-ai:latest", self.calls())

    def test_a_newer_release_keeps_the_rolling_tags_and_the_rest_is_still_mirrored(self) -> None:
        done = self.mirrored(D3)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        copied = [line.split()[-1] for line in self.calls().splitlines() if line.startswith("crane copy")]
        self.assertFalse([ref for ref in copied if ref.endswith((":latest", ":slim"))], copied)
        for ref in ("pipeshub-ai:1.4.0", "pipeshub-migrate:1.4.0-slim", "postgres:17-8", "postgres:18-8"):
            self.assertIn(f"ghcr.io/pipeshub-ai/{ref}", copied)
        self.assertIn("::warning::", done.stdout)


class BaseProposal(Sandbox):
    """base-images.yml's last job, run again after it stopped part way. A re-run keeps the run id."""

    PINS = ROOT / "contracts" / "supply-chain" / "release-bases.json"

    def attempt(self, fail: str = "") -> subprocess.CompletedProcess[str]:
        (self.dir / "digests").mkdir(exist_ok=True)
        for tag, digest in (("python-deps", D1), ("python-deps-slim", D2), ("runtime", D3)):
            (self.dir / "digests" / f"{tag}.digest").write_text(digest)
        state = self.dir
        self.stub("gh", f"""[[ -z "{fail}" || "$*" != *"{fail}"* ]] || {{ echo 'HTTP 502' >&2; exit 1; }}
case "$*" in
  *git/ref/heads/*) test -f "{state}/branch" ;;
  *git/refs*) [ ! -f "{state}/branch" ] || {{ echo 'Reference already exists' >&2; exit 1; }}
    touch "{state}/branch"; cp "{self.PINS}" "{state}/content" ;;
  *'-X PUT'*) for arg; do case "$arg" in content=*) printf '%s' "${{arg#content=}}" | /usr/bin/base64 --decode > "{state}/content" ;; esac; done ;;
  *'?ref='*) git hash-object "{state}/content" ;;
  'pr list'*) [ ! -f "{state}/pr" ] || echo https://example.invalid/pr/1 ;;
  'pr create'*) [ ! -f "{state}/pr" ] || {{ echo 'already exists' >&2; exit 1; }}; touch "{state}/pr" ;;
esac""")
        self.stub("base64", '/usr/bin/base64 < "$2" | tr -d "\\n"')
        return self.bash(step_script("base-images.yml", "propose", "Commit the new pins on a branch and open the pull request"),
                         GH_TOKEN="t", BASE_SHA="abc", RUN_URL="u", GITHUB_REPOSITORY="o/r", GITHUB_RUN_ID="5",
                         GHCR_IMAGE="ghcr.io/o/base")

    def test_a_rerun_carries_on_from_wherever_the_last_attempt_stopped(self) -> None:
        for stopped_at in ("contents/", "-X PUT", "pr create"):
            with self.subTest(stopped_at=stopped_at):
                for name in ("branch", "content", "pr"):
                    (self.dir / name).unlink(missing_ok=True)
                self.assertNotEqual(self.attempt(fail=stopped_at).returncode, 0)
                done = self.attempt()
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertTrue((self.dir / "pr").is_file())
                self.assertEqual(json.loads((self.dir / "content").read_text())["digests"]["runtime"], D3)

    def test_a_rerun_of_a_finished_job_changes_nothing(self) -> None:
        self.assertEqual(self.attempt().returncode, 0)
        self.log.write_text("")
        done = self.attempt()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("-X PUT", self.calls())
        self.assertNotIn("pr create", self.calls())


class Reruns(unittest.TestCase):
    def test_a_rerun_of_all_jobs_can_upload_its_artifacts_again(self) -> None:
        # "Re-run all jobs" keeps the run id, and upload-artifact refuses a name that run already holds.
        for workflow in ("release-publish.yml", "base-images.yml", "release-prepare.yml", "harness-security-gate.yml"):
            for job, spec in jobs(workflow).items():
                for step in spec.get("steps", []):
                    if step.get("uses", "").startswith("actions/upload-artifact@"):
                        given = step["with"]
                        self.assertTrue(given.get("overwrite") is True or "github.run_attempt" in given["name"],
                                        f"{workflow} {job}: {given['name']}")


class TrustedRootAnchor(Sandbox):
    """The guide publishes the trusted root's SHA-256, outside the bundle, and checks it before anything else."""

    GUIDE = ROOT / "docs" / "agent-harness-v2" / "guides" / "air-gapped-install.md"

    def published(self) -> str:
        found = re.findall(r"(?m)^\| `sigstore-trusted-root\.json` \| `([0-9a-f]{64})` \|$",
                           self.GUIDE.read_text(encoding="utf-8"))
        self.assertEqual(len(found), 1, "the guide publishes one SHA-256 for the trusted root")
        return found[0]

    def test_the_published_value_the_installers_pin_and_the_file_agree(self) -> None:
        pinned = re.search(r'(?m)^PIPESHUB_SIGSTORE_ROOT_SHA256="([0-9a-f]{64})"$',
                           (COMPOSE_DIR / "install.sh").read_text(encoding="utf-8"))[1]
        actual = hashlib.sha256((COMPOSE_DIR / "sigstore-trusted-root.json").read_bytes()).hexdigest()
        self.assertEqual((self.published(), pinned), (actual, actual))

    def follow_the_guide(self, root: bytes, listed: str) -> subprocess.CompletedProcess[str]:
        """The guide's commands, on a folder whose signed manifest lists the archive `listed`."""
        (block,) = [b for b in re.findall(r"(?ms)^```bash\n(.*?)^```", self.GUIDE.read_text(encoding="utf-8"))
                    if "cosign verify-blob" in b]
        script = (block.replace("<the SHA-256 above, from github.com>", self.published())
                  .replace("<version>", "1.4.0").replace("<arch>", "amd64"))
        folder = self.dir / "bundle"
        folder.mkdir(exist_ok=True)
        (folder / "sigstore-trusted-root.json").write_bytes(root)
        for name in (listed, "pipeshub-offline-1.4.0-amd64-deploy.tar.gz"):
            (folder / name).write_bytes(name.encode())
        (folder / "pipeshub-offline-1.4.0-amd64.manifest").write_text(
            f"file {listed} {hashlib.sha256(listed.encode()).hexdigest()}\n")
        self.stub("cosign", "true")
        self.stub("tar", "true")
        if not shutil.which("sha256sum"):
            self.stub("sha256sum", 'shasum -a 256 "$@"')
        self.log.write_text("")
        return self.bash(script, cwd=folder)

    def test_the_guides_commands_stop_before_anything_is_unpacked(self) -> None:
        genuine = (COMPOSE_DIR / "sigstore-trusted-root.json").read_bytes()
        archive = "pipeshub-offline-1.4.0-amd64-deploy.tar.gz"
        done = self.follow_the_guide(genuine, archive)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("tar -xzf " + archive, self.calls())
        done = self.follow_the_guide(genuine + b"\n", archive)
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn("cosign", self.calls())
        self.assertNotIn("tar ", self.calls())
        # A genuine, signed manifest of another release does not vouch for the archive about to be unpacked.
        done = self.follow_the_guide(genuine, "pipeshub-offline-1.3.0-amd64-deploy.tar.gz")
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn("tar ", self.calls())


class OwnSigningKey(Sandbox):
    """PIPESHUB_IMAGE_PUBKEY: images or bundles someone mirrored and signed with their own key."""

    def test_the_installer_checks_a_key_signed_bundle_without_the_network(self) -> None:
        # Without --trusted-root, cosign fetches Sigstore's root over the network, with a key too.
        self.stub("cosign", "true")
        installer = COMPOSE_DIR / "install.sh"
        done = self.bash(f"""eval "$(awk '/^verify_offline_bundle_signature\\(\\) \\{{/{{g=1}} g{{print}} g&&/^\\}}/{{exit}}' {installer})"
        PIPESHUB_IMAGE_PUBKEY=/k/release.pub verify_offline_bundle_signature m /r/root.json""")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("--key /k/release.pub", self.calls())
        self.assertIn("--trusted-root /r/root.json", self.calls())
        self.assertNotIn("--certificate-", self.calls())


class SigningGuards(unittest.TestCase):
    """The conditions that keep an unsigned or unapproved run from publishing. Each is one line of the workflow."""

    def test_only_these_jobs_can_sign(self) -> None:
        release_jobs = jobs("release-publish.yml")
        self.assertEqual({name for name, job in release_jobs.items()
                          if job.get("permissions", {}).get("id-token") == "write"}, {"sign", "chart", "offline-bundle"})

    def test_no_signing_step_can_be_skipped_or_fail_quietly(self) -> None:
        release_jobs = jobs("release-publish.yml")
        expected = {
            ("chart", "Sign the chart (keyless)"): "vars.RELEASE_SIGNING == 'keyless'",
            ("chart", "Sign the chart (vault-held key)"): "vars.RELEASE_SIGNING == 'key'",
            ("sign", "Sign (keyless)"): "steps.plan.outputs.on == 'true' && steps.digest.outputs.reused != 'true' "
                                        "&& vars.RELEASE_SIGNING == 'keyless'",
            ("sign", "Sign (vault-held key)"): "steps.plan.outputs.on == 'true' && steps.digest.outputs.reused != 'true' "
                                               "&& vars.RELEASE_SIGNING == 'key'",
            ("sign", "Check the signature as install.sh will"):
                "steps.plan.outputs.on == 'true' && vars.RELEASE_SIGNING == 'keyless'",
        }
        for (job, name), condition in expected.items():
            (step,) = [s for s in release_jobs[job]["steps"] if s.get("name") == name]
            self.assertEqual(step.get("if"), condition, name)
        for job in ("sign", "chart", "offline-bundle"):
            self.assertNotIn("continue-on-error", release_jobs[job])
            for step in release_jobs[job]["steps"]:
                if "sign" in step.get("name", "").lower():
                    self.assertNotIn("continue-on-error", step, step["name"])

    def test_only_a_signed_run_that_publishes_touches_what_is_published(self) -> None:
        release_jobs = jobs("release-publish.yml")
        publishes = "(needs.resolve.outputs.promote == 'true' || contains(needs.resolve.outputs.version, '-'))"
        signed = "(vars.RELEASE_SIGNING == 'keyless' || vars.RELEASE_SIGNING == 'key')"
        for name in ("mirror-ghcr", "chart", "offline-bundle", "publish-digests"):
            condition = " ".join(str(release_jobs[name].get("if")).split())
            self.assertIn(publishes, condition, name)
            self.assertIn(signed, condition, name)
            self.assertNotIn("continue-on-error", release_jobs[name], name)


class Digests(Sandbox):
    """What was built is what gets tested, signed and published: by digest, never by the candidate tag."""

    def recorded(self, job: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.bash(step_script("release-publish.yml", job, "Record the candidate's digest"), **env)

    def test_each_build_records_the_digest_it_produced(self) -> None:
        for job in ("build", "build-sandbox", "build-stores"):
            done = self.recorded(job, NAME="app", REPOSITORY="r/app", DIGEST=D1, REUSED="")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual((self.dir / "app.ref").read_text(), f"r/app@{D1}\n")
            self.assertEqual(self.recorded(job, NAME="app", REPOSITORY="r/app", DIGEST="", REUSED="").returncode, 1)

    def test_no_later_job_reads_a_candidate_tag(self) -> None:
        for name, job in (jobs("release-publish.yml") | {"scan": jobs("release-scan.yml")["scan"]}).items():
            if name in ("verify-stores", "scan", "sign", "promote"):
                text = yaml.safe_dump([s for s in job["steps"] if s.get("name") != "Remove candidate tags"])
                self.assertNotIn("outputs.candidate", text, name)

    def test_the_smoke_tests_must_have_run_the_recorded_images(self) -> None:
        for name in ("The first-run smoke ran the candidate digests", "The upgrade ran the candidate digests"):
            script = step_script("release-publish.yml", "verify", name)
            for found, code in ((D1, 0), (D2, 1)):
                with self.subTest(step=name, found=found):
                    self.stub("docker", f'printf "%s\\n" "r/app@{found}" "r/sandbox@{D1}"')
                    done = self.bash(script, TAG="1.4.0-rc.7", IMAGE="r/app", SANDBOX_IMAGE="r/sandbox",
                                     APP_CANDIDATE=f"r/app@{D1}", SANDBOX_CANDIDATE=f"r/sandbox@{D1}")
                    self.assertEqual(done.returncode, code, done.stdout + done.stderr)

    def test_a_long_answer_from_docker_is_not_mistaken_for_another_image(self) -> None:
        # The digest comes first and much follows: a reader that stops at the match breaks the writer's pipe.
        self.stub("docker", f'printf "%s\\n" "r/app@{D1}" "r/sandbox@{D1}"; yes x | head -n 200000')
        for name in ("The first-run smoke ran the candidate digests", "The upgrade ran the candidate digests"):
            done = self.bash(step_script("release-publish.yml", "verify", name), TAG="t", IMAGE="r/app",
                             SANDBOX_IMAGE="r/sandbox", APP_CANDIDATE=f"r/app@{D1}", SANDBOX_CANDIDATE=f"r/sandbox@{D1}")
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def reused(self, cosign: str, gh: str, mode: str = "keyless") -> subprocess.CompletedProcess[str]:
        self.stub("cosign", cosign)
        self.stub("gh", gh)
        return self.bash(step_script("release-publish.yml", "sign", "A reused image was signed and attested by this workflow"),
                         REPOSITORY="r/postgres", DIGEST=D1, MODE=mode, GITHUB_REPOSITORY="o/r")

    def test_a_reused_image_needs_its_own_signature_and_provenance(self) -> None:
        for mode in ("keyless", "key"):
            with self.subTest(mode=mode):
                self.assertEqual(self.reused("true", "true", mode).returncode, 0)
                self.assertEqual(self.reused('[ "$1" != verify ]', "true", mode).returncode, 1)
                self.assertEqual(self.reused("true", "exit 1", mode).returncode, 1)
        self.assertIn(f"gh attestation verify oci://index.docker.io/r/postgres@{D1} --repo o/r --cert-identity-regex",
                      self.calls())
        self.assertIn("release-publish\\.yml@refs/tags/v", self.calls())

    def test_a_reused_postgres_image_is_marked_for_the_sign_job(self) -> None:
        build = {s.get("name"): s for s in jobs("release-publish.yml")["build-stores"]["steps"]}
        self.assertEqual(build["Is this PostgreSQL revision already published"]["id"], "published")
        record = build["Record the candidate's digest"]
        self.assertEqual(record["env"]["REUSED"], "${{ steps.published.outputs.exists }}")
        self.assertIn("steps.published.outputs.digest", record["env"]["DIGEST"])
        self.assertIn("*.reused", build["Keep the candidate's digest"]["with"]["path"])
        for reused, marked in (("", False), ("false", False), ("true", True)):
            with self.subTest(reused=reused):
                done = self.recorded("build-stores", NAME="postgres-18", REPOSITORY="r/postgres", DIGEST=D1,
                                     REUSED=reused)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual((self.dir / "postgres-18.reused").exists(), marked)

    def test_the_reuse_check_runs_for_exactly_the_reused_images(self) -> None:
        job = jobs("release-publish.yml")["sign"]
        (step,) = [s for s in job["steps"] if s.get("name") == "A reused image was signed and attested by this workflow"]
        self.assertEqual(step.get("if"), "steps.plan.outputs.on == 'true' && steps.digest.outputs.reused == 'true'")
        self.assertNotIn("continue-on-error", step)
        names = [s.get("name") for s in job["steps"]]
        self.assertLess(names.index(step["name"]), names.index("Record the digest"))

    def test_a_reused_image_is_never_signed_or_attested_again(self) -> None:
        steps = {s.get("name"): s for s in jobs("release-publish.yml")["sign"]["steps"]}
        for name in ("Sign (keyless)", "Sign (vault-held key)", "Attest build provenance"):
            self.assertIn("steps.digest.outputs.reused != 'true'", steps[name]["if"], name)

    def test_the_candidate_marked_reused_is_reported_as_reused(self) -> None:
        script = step_script("release-publish.yml", "sign", "The candidate's digest")
        (self.dir / "candidates").mkdir()
        (self.dir / "candidates" / "postgres-18.ref").write_text(f"r/postgres@{D1}\n")
        env = {"CANDIDATE": "postgres-18", "REPOSITORY": "r/postgres"}
        self.assertEqual(self.bash(script, **env).returncode, 0)
        self.assertNotIn("reused", self.outputs())
        (self.dir / "candidates" / "postgres-18.reused").write_text("")
        self.bash(script, **env)
        self.assertIn("reused=true", self.outputs())
        self.assertEqual(self.bash(script, CANDIDATE="postgres-18", REPOSITORY="r/app").returncode, 1)


class CandidateChecks(Sandbox):
    def test_node_is_read_from_the_candidate_image_itself(self) -> None:
        script = step_script("release-publish.yml", "verify", "Node.js in the candidate image")
        for version, code in (("v24.9.0", 0), ("v22.0.0", 0), ("v20.19.0", 1), ("", 1)):
            with self.subTest(version=version):
                self.stub("docker", f"echo '{version}'")
                done = self.bash(script, APP_CANDIDATE=f"r/app@{D1}")
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        self.assertNotIn("imagetools", self.calls())


class ImageLabels(Sandbox):
    def built(self, **change: str | None) -> subprocess.CompletedProcess[str]:
        """The verify step, on an image labelled as the Dockerfile labels it, but for `change`."""
        capabilities = re.search(r'LABEL ai\.pipeshub\.capabilities="([^"]+)"', (ROOT / "Dockerfile").read_text())[1]
        labels = {release.VERSION_LABEL: "1.4.0", release.CAPABILITIES_LABEL: capabilities, **change}
        (self.dir / "labels.json").write_text(json.dumps({k: v for k, v in labels.items() if v is not None}))
        self.stub("docker", f'cat "{self.dir}/labels.json"')
        return self.bash(step_script("release-publish.yml", "verify", "The candidate says its release and what it can run"),
                         APP_CANDIDATE=f"r/app@{D1}", VERSION="1.4.0")

    def test_the_dockerfile_keeps_every_capability_the_chart_assumes(self) -> None:
        done = self.built()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    NEWER_STORES = ("external-store-tls", "kafka-env-config")

    def test_auto_is_what_the_chart_makes_of_it_for_a_release(self) -> None:
        self.assertEqual(release.chart_capabilities(), {"sandbox-broker", "agent-harness", "secret-key-file", *self.NEWER_STORES})

    def chart_with_auto(self, tail: str) -> set[str]:
        """The capabilities the check reads when the last lines of the `auto` block are `tail`."""
        chart = release.REPO / release.CHART
        now = '{{- $caps = append $caps "secret-key-file" -}}{{- end -}}\n'
        helpers = (chart / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
        self.assertEqual(helpers.count(now), 1)
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / release.CHART
            (copy / "templates").mkdir(parents=True)
            (copy / "values.yaml").write_text((chart / "values.yaml").read_text(encoding="utf-8"), encoding="utf-8")
            (copy / "templates" / "_helpers.tpl").write_text(helpers.replace(now, tail + "\n"), encoding="utf-8")
            return release.chart_capabilities(Path(tmp))

    def test_auto_is_read_to_its_own_end_however_it_is_laid_out(self) -> None:
        key = '{{- $caps = append $caps "secret-key-file" -}}'
        new = '{{- $caps = append $caps "new-one" -}}'
        for tail in (f"{key}{{{{- end -}}}}\n{new}", f"\n{key}\n{{{{- end -}}}}\n{new}", f"\n{key}\n{{{{ end }}}}\n{new}"):
            with self.subTest(tail=tail):
                self.assertEqual(self.chart_with_auto(tail),
                                 {"sandbox-broker", "agent-harness", "secret-key-file", "new-one", *self.NEWER_STORES})

    def test_a_form_of_auto_the_check_cannot_read_stops_the_release(self) -> None:
        key = '{{- $caps = append $caps "secret-key-file" -}}'
        for added in ('{{- $caps = prepend $caps "new-one" -}}', '{{- $caps = append $caps (printf "new-%s" "one") -}}',
                      '{{- $more := list "new-one" -}}{{- $caps = concat $caps $more -}}', '{{- $caps = append $caps "New_One" -}}',
                      '{{- with "new-one" -}}{{- $caps = append $caps . -}}{{- end -}}', '{{- range list "new-one" -}}{{- end -}}'):
            for end in ("{{- end -}}\n", "\n{{- end -}}\n"):
                with self.subTest(added=added, end=end), self.assertRaisesRegex(SystemExit, "cannot read what image.capabilities=auto adds"):
                    self.chart_with_auto(key + end + added)

    def test_an_image_without_its_version_or_a_capability_is_not_released(self) -> None:
        chart = sorted(release.chart_capabilities())
        cases = [{release.VERSION_LABEL: None}, {release.VERSION_LABEL: ""}, {release.VERSION_LABEL: "1.3.0"},
                 {release.CAPABILITIES_LABEL: None}]
        cases += [{release.CAPABILITIES_LABEL: ",".join(c for c in chart if c != gone)} for gone in chart]
        for change in cases:
            with self.subTest(change=change):
                done = self.built(**change)
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("::error::", done.stdout)


class PostgresRevision(Sandbox):
    def lookup(self, crane: str) -> subprocess.CompletedProcess[str]:
        self.stub("crane", crane)
        return self.bash(step_script("release-publish.yml", "build-stores", "Is this PostgreSQL revision already published"),
                         REF="r/postgres:18-8", SOURCE_HASH="abc",
                         POSTGRES_IMAGE="r/postgres")

    def test_a_published_revision_is_reused_only_from_the_same_sources(self) -> None:
        found = 'case "$1" in digest) echo ' + D1 + ' ;; config) echo \'{"config":{"Labels":{"ai.pipeshub.source":"%s"}}}\' ;; esac'
        done = self.lookup(found % "abc")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("exists=true", self.outputs())
        self.assertIn(f"digest={D1}", self.outputs())
        self.assertNotIn("crane copy", self.calls())
        self.assertEqual(self.lookup(found % "other").returncode, 1)

    def test_absent_is_built_and_unknown_stops(self) -> None:
        self.assertEqual(self.lookup("echo 'MANIFEST_UNKNOWN: manifest unknown' >&2; exit 1").returncode, 0)
        self.assertIn("exists=false", self.outputs())
        self.assertEqual(self.lookup("echo 'UNAUTHORIZED' >&2; exit 1").returncode, 1)

    def test_a_build_that_fails_under_emulation_is_tried_again(self) -> None:
        script = step_script("release-publish.yml", "build-stores", "Build the PostgreSQL layers")
        for failures, code in ((0, 0), (4, 0), (5, 1)):
            with self.subTest(failures=failures):
                count = self.dir / "count"
                count.write_text("")
                self.stub("docker", f'echo x >>{count}; [ "$(wc -l <{count})" -gt {failures} ]')
                done = self.bash(script, PG_MAJOR="17")
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                self.assertEqual(done.stdout.count("::warning::"), failures)
        build = {s.get("name"): s for s in jobs("release-publish.yml")["build-stores"]["steps"]}
        push = build["Build and push the PostgreSQL candidate"]
        self.assertEqual(build["Build the PostgreSQL layers"]["if"], push["if"])
        self.assertIn(f"--platform {push['with']['platforms']} --build-arg PG_MAJOR=17 {push['with']['context']}", self.calls())

    def test_the_store_smoke_needs_a_migrated_database(self) -> None:
        smoke = COMPOSE_DIR / "tests" / "store_images_smoke.sh"
        for tables, code in (("42", 0), ("0", 1)):
            with self.subTest(tables=tables):
                # Compose does not find a service whose profile is off, and pipeshub-migrate depends on postgres.
                self.stub("docker", f"""case "$*" in
                    *" psql "*) echo {tables} ;;
                    *pipeshub-migrate) [ "$COMPOSE_PROFILES" = postgres,postgres-migrate ] || exit 1 ;; esac""")
                done = self.bash(f"bash {smoke}", PG_CANDIDATE="r/postgres:x", MIGRATE_CANDIDATE="r/migrate:x")
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        self.assertIn("run --rm --no-deps pipeshub-migrate", self.calls())


    def test_the_revision_recorded_here_matches_its_sources(self) -> None:
        done = self.bash(step_script("release-publish.yml", "preflight", "The PostgreSQL image revision matches its sources"))
        self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-2000:])


    def test_the_preflight_stops_on_a_stale_revision(self) -> None:
        compose = self.dir / "deployment" / "docker-compose"
        (compose / "tests").mkdir(parents=True)
        (compose / "postgres").mkdir()
        (compose / "postgres" / "image-rev.txt").write_text("# comment\n9 abc\n")
        script = step_script("release-publish.yml", "preflight", "The PostgreSQL image revision matches its sources")
        for code in (1, 0):
            with self.subTest(code=code):
                (compose / "tests" / "pg_image_rev_test.sh").write_text(f"exit {code}\n")
                self.assertEqual(self.bash(script, cwd=self.dir).returncode, code)
        self.assertIn("rev=9", self.outputs())


class Chart(Sandbox):
    def package(self, version: str, repo: Path = ROOT) -> Path:
        out = self.dir / f"chart-{version}"
        package = release.package_chart(version, out, repo)
        shutil.rmtree(repo / release.CHART / "charts", ignore_errors=True)
        return package

    def test_the_chart_takes_the_release_version(self) -> None:
        need(HELM, "helm")
        package = self.package("9.8.7")
        meta = yaml.safe_load(release.chart_members(package)["Chart.yaml"])
        self.assertEqual((meta["version"], meta["appVersion"]), ("9.8.7", "9.8.7"))

    def test_same_content_is_told_from_changed_content(self) -> None:
        need(HELM, "helm")
        first = self.package("9.8.7")
        copy = self.dir / "again.tgz"
        shutil.copy(first, copy)
        again = self.package("9.8.7")
        self.assertEqual(release.chart_members(copy), release.chart_members(again))
        self.assertNotEqual(release.chart_members(copy), release.chart_members(self.package("9.8.8")))

    def test_a_file_the_chart_is_not_meant_to_hold_stops_the_release(self) -> None:
        need(HELM, "helm")
        repo = self.dir / "repo"
        for rel in (release.CHART, release.VENDOR, release.CHART_FILES.parent):
            shutil.copytree(ROOT / rel, repo / rel)
        for extra in ("templates/extra.yaml", "templates/more/extra.yaml", "values-mine.yaml"):
            with self.subTest(extra=extra):
                path = repo / release.CHART / extra
                path.parent.mkdir(exist_ok=True)
                path.write_text("")
                with self.assertRaises(SystemExit) as refused:
                    self.package("9.8.7", repo)
                self.assertIn(extra, str(refused.exception))
                self.assertFalse((self.dir / "chart-9.8.7" / "pipeshub-ai-9.8.7.tgz").exists())
                path.unlink()

    def test_every_tracked_chart_file_is_listed(self) -> None:
        tracked = subprocess.run(["git", "ls-files"], cwd=ROOT / release.CHART, capture_output=True, text=True,
                                 check=True).stdout.split()
        extra = release.unexpected_chart_files(tracked)
        self.assertEqual(extra, [], release.unlisted_message(extra))

    def test_the_list_is_checked_in_every_pull_request(self) -> None:
        required = (ROOT / ".github" / "required-checks.txt").read_text(encoding="utf-8").splitlines()
        job = jobs("main.yml")["connector-coverage"]
        self.assertIn(job["name"], required)
        # Its only condition is the answer that it has not passed on the pull request yet (rerun-gate.yml).
        self.assertEqual(job.get("if"), """${{ !contains(needs.rerun-gate.outputs.passed, '"connector-coverage"') }}""")
        self.assertTrue(any("scripts/run_script_tests.py" in step.get("run", "") for step in job["steps"]))
        message = release.unlisted_message(["templates/new.yaml"])
        self.assertIn(str(release.CHART_FILES), message)
        self.assertTrue(message.endswith("\ntemplates/new.yaml"), message)

    def push(self, published: str, unpullable: str = "", tag_moved_to: str = "") -> subprocess.CompletedProcess[str]:
        """The chart job's step; `published` is what the registry holds at the version: nothing, same or other."""
        need(HELM, "helm")
        existing = self.package("9.8.7")
        if published == "other":
            existing = self.package("9.8.8")
        shutil.copy(existing, self.dir / "published.tgz")
        state = self.dir / "pushed"
        self.stub("helm", f"""case "$1" in
  registry) cat >/dev/null ;;
  push) touch "{state}"; printf 'Pushed: ghcr.io/o/charts/pipeshub-ai:9.8.7\\nDigest: {D1}\\n' >&2 ;;
  *) exec "{HELM}" "$@" ;;
esac""")
        have = "true" if published != "nothing" else f'test -f "{state}"'
        layer = json.dumps({"layers": [{"mediaType": release.CHART_LAYER, "digest": D3}]})
        tag_digest = tag_moved_to or D1
        self.stub("crane", f"""if [ "$1" = blob ]; then cat "{self.dir}/published.tgz"; exit; fi
if [ "$1" = manifest ] && [ "$2" = "ghcr.io/o/charts/pipeshub-ai@{tag_digest}" ]; then echo '{layer}'; exit; fi
if [ "$1" = manifest ]; then
  [ -d "$DOCKER_CONFIG" ] && [ -z "$(ls -A "$DOCKER_CONFIG")" ] || {{ echo "signed-in lookup" >&2; exit 1; }}
  [ -z "{unpullable}" ] || [[ "$2" != *"{unpullable}"* ]]; exit; fi
if {have}; then echo {tag_digest}; else echo MANIFEST_UNKNOWN >&2; exit 1; fi""")
        done = self.bash(step_script("release-publish.yml", "chart", "Package and push the chart"),
                         VERSION="9.8.7", CHARTS="ghcr.io/o/charts", GH_TOKEN="t", ACTOR="a")
        shutil.rmtree(ROOT / release.CHART / "charts", ignore_errors=True)
        return done

    def test_the_images_of_a_default_install_are_the_charts(self) -> None:
        need(HELM, "helm")
        images = release.chart_images(self.package("9.8.7"))
        self.assertIn("pipeshubai/pipeshub-ai:9.8.7-slim", images)
        self.assertIn("pipeshubai/pipeshub-sandbox:9.8.7", images)
        for store in ("mongo", "redis", "neo4j", "qdrant", "docker"):
            self.assertTrue(any(store in image for image in images), (store, images))

    def test_a_chart_naming_an_image_that_is_not_there_is_not_published(self) -> None:
        done = self.push("nothing", unpullable="neo4j")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("neo4j", done.stderr)
        self.assertNotIn("helm push", self.calls())

    def test_a_new_version_is_pushed_and_pinned_by_digest(self) -> None:
        done = self.push("nothing")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("helm push", self.calls())
        self.assertIn(f"ref=ghcr.io/o/charts/pipeshub-ai@{D1}", self.outputs())

    def test_the_digest_signed_is_the_one_pushed_even_if_the_tag_has_moved(self) -> None:
        done = self.push("nothing", tag_moved_to=D2)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"ref=ghcr.io/o/charts/pipeshub-ai@{D1}", self.outputs())

    def test_a_published_version_is_never_replaced(self) -> None:
        done = self.push("other")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertNotIn("helm push", self.calls())

    def preflight_chart(self, unpullable: str, ref_type: str = "branch") -> subprocess.CompletedProcess[str]:
        need(HELM, "helm")
        self.stub("crane", f"""if [ "$1" = manifest ]; then [ -z "{unpullable}" ] || [[ "$2" != *"{unpullable}"* ]]; exit; fi
echo MANIFEST_UNKNOWN >&2; exit 1""")
        done = self.bash(step_script("release-publish.yml", "preflight", "The chart can be published"),
                         VERSION="9.8.7", SIGNING="keyless", REF_TYPE=ref_type, GH_TOKEN="t", ACTOR="a")
        shutil.rmtree(ROOT / release.CHART / "charts", ignore_errors=True)
        return done

    def test_the_preflight_checks_the_chart_before_this_releases_images_exist(self) -> None:
        done = self.preflight_chart("pipeshubai/pipeshub-")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        done = self.preflight_chart("neo4j")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("neo4j", done.stderr)

    def registry(self, job: str, name: str, **env: str) -> subprocess.CompletedProcess[str]:
        """A chart step against a registry that answers DENIED about the version."""
        need(HELM, "helm")
        self.stub("helm", f"""case "$1" in
  registry) cat >/dev/null ;;
  push) : ;;
  *) exec "{HELM}" "$@" ;;
esac""")
        self.stub("crane", """[ "$1" != manifest ] || exit 0
echo 'DENIED: denied' >&2; exit 1""")
        done = self.bash(step_script("release-publish.yml", job, name), VERSION="9.8.7", GH_TOKEN="t", ACTOR="a", **env)
        shutil.rmtree(ROOT / release.CHART / "charts", ignore_errors=True)
        return done

    def test_an_unclear_registry_warns_before_the_build_and_stops_the_push(self) -> None:
        early = self.registry("preflight", "The chart can be published", SIGNING="keyless", REF_TYPE="tag")
        self.assertEqual(early.returncode, 0, early.stdout + early.stderr)
        self.assertIn("::warning::", early.stdout)
        self.assertIn("by hand", early.stdout)
        late = self.registry("chart", "Package and push the chart", CHARTS="ghcr.io/o/charts")
        self.assertEqual(late.returncode, 1, late.stdout + late.stderr)
        self.assertIn("Nothing was pushed", late.stderr)
        self.assertNotIn("helm push", self.calls())

    def test_images_in_flow_mappings_are_seen(self) -> None:
        for line in ("- {name: a, image: r/x:1}", "  c: { image: \"r/x:1\" }", "  - image: r/x:1"):
            self.assertEqual(release._IMAGE_LINE.findall(line), ["r/x:1"], line)

    def test_a_rerun_with_the_same_content_only_signs(self) -> None:
        done = self.push("same")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("helm push", self.calls())
        self.assertIn(f"ref=ghcr.io/o/charts/pipeshub-ai@{D1}", self.outputs())

    def test_a_new_release_changes_nothing_kubernetes_refuses_to_change(self) -> None:
        """The chart's version moves with every release, so no selector or volume claim may carry it."""
        need(HELM, "helm")

        def fixed(version: str) -> dict[tuple[str, str], Any]:
            text = subprocess.run([HELM, "template", "r", str(self.package(version)), *(word for value in release.RENDER_VALUES for word in ("--set", value))],
                                  check=True, capture_output=True, text=True).stdout
            out = {}
            for doc in filter(None, yaml.safe_load_all(text)):
                spec = doc.get("spec") or {}
                if doc.get("kind") in ("Deployment", "StatefulSet", "DaemonSet"):
                    out[doc["kind"], doc["metadata"]["name"]] = [
                        spec.get(key) for key in ("selector", "serviceName", "volumeClaimTemplates", "podManagementPolicy")]
            return out

        before = fixed("9.8.7")
        self.assertTrue(any(value[2] for value in before.values()))
        self.assertEqual(before, fixed("9.9.0-rc.1"))
        shutil.rmtree(ROOT / release.CHART / "charts", ignore_errors=True)


class PrepareRelease(Sandbox):
    """release-prepare.yml: the pull request that gives the tree the version about to be tagged."""

    def chart(self, version: str, app_version: str) -> Path:
        path = self.dir / "tree" / release.CHART / "Chart.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = (ROOT / release.CHART / "Chart.yaml").read_text(encoding="utf-8")
        text = re.sub(r"(?m)^version: .*", f"version: {version}", text)
        path.write_text(re.sub(r"(?m)^appVersion: .*", f'appVersion: "{app_version}"', text), encoding="utf-8")
        return path

    def test_the_chart_is_left_alone_only_when_both_versions_are_right(self) -> None:
        script = step_script(PREPARE, "record", "Look at the Helm chart's version")
        for chart, app, version, changed in (
                ("1.4.0", "1.4.0", "1.4.0", "false"), ("1.4.0-rc.1", "1.4.0-rc.1", "1.4.0-rc.1", "false"),
                ("1.4.0-rc.1", "1.4.0-rc.1", "1.4.0", "true"), ("0.2.1", "1.4.0", "1.4.0", "true"),
                ("1.4.0", "1.0.0", "1.4.0", "true"), ("1.3.0", "1.3.0", "1.3.1", "true")):
            with self.subTest(chart=chart, app=app, version=version):
                self.chart(chart, app)
                done = self.bash(script, cwd=self.dir / "tree", VERSION=version)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(self.outputs(), f"changed={changed}\n")

    def open_pr(self, version: str, base: str, heads: bool, chart: bool) -> subprocess.CompletedProcess[str]:
        source = self.chart("1.3.0", "1.3.0")
        (self.dir / "heads").mkdir(exist_ok=True)
        (self.dir / "heads" / "released_heads.json").write_text(json.dumps({"release": f"v{version}", "epochs": {"a": 1}, "edited": []}))
        self.stub("gh", f"""case "$*" in
  *raw+json*) cat "{source}" ;;
  *'-X PUT'*) for arg; do case "$arg" in content=*) path=$4; printf '%s' "${{arg#content=}}" | /usr/bin/base64 --decode > "{self.dir}/put-${{path##*/}}" ;; esac; done; echo c1 ;;
  *'?ref='*) echo blob ;;
  'pr create'*) : ;;
esac""")
        # The workflow runs on Linux; these two take other options on macOS.
        self.stub("base64", '/usr/bin/base64 < "$2" | tr -d "\\n"')
        self.stub("sed", '''if [ "$1" = -i ] && ! /usr/bin/sed --version >/dev/null 2>&1; then shift; exec /usr/bin/sed -i '' "$@"; fi
exec /usr/bin/sed "$@"''')
        return self.bash(step_script(PREPARE, "open-pr", "Commit it on a branch and open the pull request"),
                         VERSION=version, BASE=base, BASE_SHA="abc", RUN_URL="u", GH_TOKEN="t", GITHUB_REPOSITORY="o/r",
                         GITHUB_RUN_ID="5", HEADS_CHANGED=str(heads).lower(), CHART_CHANGED=str(chart).lower())

    def test_both_versions_are_set_in_the_one_pull_request(self) -> None:
        for version, base in (("1.4.0", "main"), ("1.4.0-rc.1", "main"), ("1.3.1", "release/1.3")):
            with self.subTest(version=version, base=base):
                self.log.write_text("")
                done = self.open_pr(version, base, heads=True, chart=True)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                written = (self.dir / "put-Chart.yaml").read_text()
                chart = yaml.safe_load(written)
                self.assertEqual((chart["version"], chart["appVersion"]), (version, version))
                # Only the two lines differ from what was there.
                before = self.chart("1.3.0", "1.3.0").read_text()
                self.assertEqual(sum(a != b for a, b in zip(before.splitlines(), written.splitlines())), 2)
                self.assertEqual(release.chart_version_problems(version, self.tree(written)), [])
                self.assertTrue((self.dir / "put-released_heads.json").is_file())
                self.assertEqual(self.calls().count("gh pr create"), 1)
                self.assertIn(f"--base {base} --head release/record-heads-v{version}-{base.replace('/', '-')}", self.calls())

    def tree(self, chart: str) -> Path:
        tree = self.dir / "written"
        (tree / release.CHART).mkdir(parents=True, exist_ok=True)
        (tree / release.CHART / "Chart.yaml").write_text(chart, encoding="utf-8")
        return tree

    def test_the_chart_alone_is_enough_for_a_pull_request(self) -> None:
        done = self.open_pr("1.3.1", "main", heads=False, chart=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse((self.dir / "put-released_heads.json").exists())
        self.assertTrue((self.dir / "put-Chart.yaml").is_file())
        job = jobs(PREPARE)["open-pr"]
        self.assertIn("needs.record.outputs.chart == 'true'", job["if"])

    def test_the_job_that_can_write_runs_no_code_from_the_branch(self) -> None:
        prepare = jobs(PREPARE)
        self.assertNotIn("permissions", prepare["record"])
        self.assertFalse(any("checkout" in step.get("uses", "") for step in prepare["open-pr"]["steps"]))


class BundleCheck(Sandbox):
    def test_the_preflight_stops_on_a_bundle_image_nobody_can_read(self) -> None:
        need(DOCKER, "docker compose")
        script = step_script("release-publish.yml", "preflight", "The offline bundle's images can be read")
        for unreadable, code in (("neo4j", 1), ("pipeshubai/pipeshub-", 0)):
            with self.subTest(unreadable=unreadable):
                self.stub("crane", f'[[ "$2" != *"{unreadable}"* ]]')
                done = self.bash(script, VERSION="9.8.7")
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        self.assertRegex(self.calls(), r"crane manifest neo4j@sha256:[0-9a-f]{64}")


class OfflineBundle(Sandbox):
    def default_stack(self) -> list[str]:
        """What a default install runs, with the profiles install.sh itself derives from env.template."""
        script = f"""
        eval "$(awk '/^derive_compose_profiles\\(\\) \\{{/{{g=1}} g{{print}} g&&/^\\}}/{{exit}}' {COMPOSE_DIR}/install.sh)"
        opt_in_profiles() {{ :; }}
        for key in DATA_STORE KV_STORE_TYPE MESSAGE_BROKER SANDBOX_MODE; do
          export "$key=$(sed -n "s/^$key=//p" {COMPOSE_DIR}/env.template)"
        done
        COMPOSE_PROFILES="$(derive_compose_profiles)" IMAGE_TAG=1.4.0 \\
          docker compose --env-file {COMPOSE_DIR}/env.template -f {COMPOSE_DIR}/docker-compose.yml config --images"""
        done = self.bash(script)
        self.assertEqual(done.returncode, 0, done.stderr)
        return sorted(set(done.stdout.split()))

    def test_the_image_list_is_the_default_stack(self) -> None:
        need(DOCKER, "docker compose")
        images = release.bundle_images("1.4.0")
        self.assertEqual(images, self.default_stack())
        self.assertIn("pipeshubai/pipeshub-sandbox:1.4.0", images)
        self.assertTrue(any(i.startswith("mongo:") for i in images) and any(i.startswith("qdrant/") for i in images))

    def test_every_third_party_image_has_a_reviewed_digest_and_nothing_else_is_locked(self) -> None:
        need(DOCKER, "docker compose")
        lock = yaml.safe_load((ROOT / release.BUNDLE_LOCK).read_text(encoding="utf-8"))["services"]
        locked = [service["image"] for service in lock.values()]
        for image in locked:
            self.assertRegex(image, r"^[^@]+@sha256:[0-9a-f]{64}$")
        third_party = [i for i in release.bundle_images("1.4.0") if not release.released_by_this_run(i, "1.4.0")]
        self.assertEqual(sorted(image.partition("@")[0] for image in locked), third_party)

    def test_an_image_without_a_reviewed_digest_stops_the_bundle(self) -> None:
        need(DOCKER, "docker compose")
        tree = self.dir / "tree"
        shutil.copytree(COMPOSE_DIR, tree / release.COMPOSE, ignore=shutil.ignore_patterns("tests"))
        (tree / release.BUNDLE_LOCK).parent.mkdir(parents=True)
        lock = (ROOT / release.BUNDLE_LOCK).read_text(encoding="utf-8")
        (tree / release.BUNDLE_LOCK).write_text(re.sub(r"(image: redis:[^@]+)@sha256:\w+", r"\1", lock))
        with self.assertRaises(SystemExit) as stopped:
            release.bundle_sources("1.4.0", tree)
        self.assertIn("redis:", str(stopped.exception))

    def test_the_bundle_loads_with_the_installer_and_carries_its_own_files(self) -> None:
        need(DOCKER, "docker compose")
        self.stub("docker", f"""case "$1" in
  compose) exec "{DOCKER}" "$@" ;;
  save) shift; printf '%s\\n' "$@" ;;
  load) cat > "{self.dir}/loaded" ;;
  image) grep -qxF "${{@: -1}}" "{self.dir}/loaded" ;;
esac""")
        if not shutil.which("sha256sum"):
            self.stub("sha256sum", 'shasum -a 256 "$@"')
        if subprocess.run(["split", "-d", "-a", "2", "-b", "1k", "-", str(self.dir / "s.")], input=b"x",
                          capture_output=True).returncode:
            self.skipTest("needs GNU split")
        out = self.dir / "bundle"
        done = self.bash(f"bash scripts/release_offline_bundle.sh 1.4.0 arm64 pipeshubai/pipeshub-ai@{D2} "
                         f"pipeshubai/pipeshub-sandbox@{D3} {out}")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        calls = self.calls()
        self.assertIn(f"pull --platform linux/arm64 pipeshubai/pipeshub-ai@{D2}", calls)
        self.assertIn(f"tag pipeshubai/pipeshub-sandbox@{D3} pipeshubai/pipeshub-sandbox:1.4.0", calls)
        for ref in release.bundle_images("1.4.0"):
            self.assertIn(f"image {ref}\n", done.stdout)
        # Nothing is pulled by a tag: each third-party image comes by its reviewed digest and is then given its name.
        pulled = [line.split()[-1] for line in calls.splitlines() if line.startswith("docker pull ")]
        self.assertEqual([ref for ref in pulled if "@sha256:" not in ref], [])
        for image, source in release.bundle_sources("1.4.0"):
            if not release.released_by_this_run(image, "1.4.0"):
                self.assertIn(source, pulled)
                self.assertIn(f"docker tag {source} {image}\n", calls)

        sums = (out / "pipeshub-offline-1.4.0-arm64.SHA256SUMS").read_text().split("\n")[:-1]
        self.assertEqual({line.split()[1] for line in sums},
                         {p.name for p in out.iterdir() if not p.name.endswith("SHA256SUMS")})
        for line in sums:
            digest, name = line.split()
            self.assertEqual(hashlib.sha256((out / name).read_bytes()).hexdigest(), digest, name)

        manifest = out / "pipeshub-offline-1.4.0-arm64.manifest"
        installer = COMPOSE_DIR / "install.sh"
        loaded = self.bash(f"""
        for fn in sha256_file refuse_bundle load_offline_bundle; do
          eval "$(awk -v fn="$fn" '$0 ~ "^"fn"\\\\(\\\\) \\\\{{"{{g=1}} g{{print}} g&&/^\\}}/{{exit}}' {installer})"
        done
        eval "$(grep -E '^OFFLINE_BUNDLE_SCHEMA=' {installer})"
        info() {{ :; }}; success() {{ echo "$*"; }}; warn() {{ :; }}; error() {{ echo "$*" >&2; }}
        load_offline_bundle {manifest} off""")
        self.assertEqual(loaded.returncode, 0, loaded.stdout + loaded.stderr)

        unpacked = self.dir / "unpacked"
        shutil.unpack_archive(out / "pipeshub-offline-1.4.0-arm64-deploy.tar.gz", unpacked, filter="data")
        compose = unpacked / "deployment" / "docker-compose"
        self.assertTrue((compose / "install.sh").is_file())
        self.assertFalse((compose / "tests").exists())
        listed = self.bash(f"COMPOSE_PROFILES={release.default_profiles()} IMAGE_TAG=1.4.0 docker compose "
                           f"--env-file env.template -f docker-compose.yml config --images", cwd=compose)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        # The files the first-run installer downloads beside the Compose file, by its own rule.
        needed = self.bash(f"""eval "$(sed -n '/^compose_download_files() {{/,/^}}/p' {ROOT}/install.sh)"
        compose_download_files docker-compose.yml""", cwd=compose).stdout.split()
        self.assertTrue(needed)
        for rel in needed:
            self.assertTrue((compose / rel).is_file(), rel)


class ReleaseBases(Sandbox):
    PINS = ROOT / "contracts" / "supply-chain" / "release-bases.json"

    def test_releases_pull_the_pinned_repository_and_digests(self) -> None:
        self.stub("docker", "true")
        done = self.bash(step_script("release-publish.yml", "build", "Pull base images by digest"), PYTHON_DEPS_TAG="python-deps")
        self.assertEqual(done.returncode, 0, done.stderr)
        pins = json.loads(self.PINS.read_text())
        for tag in ("python-deps", "runtime"):
            self.assertIn(f"docker pull {pins['repository']}@{pins['digests'][tag]}", self.calls())


class Dependabot(unittest.TestCase):
    def test_every_dockerfile_is_watched(self) -> None:
        config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
        watched = [d.strip("/") for u in config["updates"] if u["package-ecosystem"] == "docker"
                   for d in u.get("directories", [u.get("directory", "")])]
        tracked = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                                 capture_output=True, text=True, check=True).stdout.split("\n")
        parents = {f: Path(f).parent.as_posix().removeprefix(".") for f in tracked if Path(f).name.startswith("Dockerfile")
                   and not f.endswith(".dockerignore")}
        missing = [f for f, parent in parents.items() if not any(fnmatch.fnmatchcase(parent, d) for d in watched)]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
