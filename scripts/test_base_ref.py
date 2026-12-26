"""Run: python3 -m unittest discover -s scripts -p 'test_base_ref.py'

CI and base-images.yml take the base images from contracts/supply-chain/release-bases.json.
"""

from __future__ import annotations

import base64
import json
import re
import unittest

import yaml
from test_release_artifacts import D1, D2, D3, ROOT, Sandbox, jobs, step_script


class BasePins(Sandbox):
    PINS = ROOT / "contracts" / "supply-chain" / "release-bases.json"

    def test_every_workflow_that_builds_on_a_base_takes_the_pinned_digest(self) -> None:
        pins = json.loads(self.PINS.read_text())
        self.stub("docker", "true")
        seen = set()
        for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            if path.name in ("base-images.yml", "release-publish.yml"):
                continue
            for job in (yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]).values():
                for step in job.get("steps", []):
                    script = step.get("run", "")
                    self.assertNotRegex(script, r"pipeshub-ai-base:", f"{path.name} builds on a moving base tag")
                    if "base_ref.py" not in script:
                        continue
                    seen.add(path.name)
                    exported = self.dir / "env"
                    exported.write_text("")
                    self.log.write_text("")
                    done = self.bash(script, GITHUB_ENV=str(exported))
                    self.assertEqual(done.returncode, 0, done.stderr)
                    # Either the names are exported for a later build, or the step builds with them itself.
                    given = exported.read_text().split() or re.findall(r"--build-arg (\S+)", self.calls())
                    self.assertEqual(sorted(line.split("=")[0] for line in given),
                                     ["PYTHON_DEPS_IMAGE", "RUNTIME_BASE_IMAGE"], path.name)
                    for line in given:
                        self.assertRegex(line, r"^\w+=(ghcr\.io/pipeshub-ai|pipeshubai)/pipeshub-ai-base@sha256:", path.name)
                        self.assertIn(line.split("@")[1], pins["digests"].values(), path.name)
        self.assertLessEqual({"e2e-smoke.yml", "integration-tests.yml", "arm64-smoke.yml", "helm-chart.yml",
                              "perf-harness.yml"}, seen)

    def test_a_digest_change_is_in_the_path_filters(self) -> None:
        for name in ("arm64-smoke.yml", "sdk-tests.yml", "helm-chart.yml"):
            workflow = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
            self.assertIn("contracts/supply-chain/release-bases.json", workflow[True]["pull_request"]["paths"], name)

    def test_a_commit_without_pinned_bases_still_builds(self) -> None:
        for name in ("integration-tests.yml", "integration-tests-ollama.yml"):
            workflow = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
            (script,) = [s["run"] for job in workflow["jobs"].values() for s in job.get("steps", [])
                         if "base_ref.py" in s.get("run", "")]
            self.stub("docker", "true")
            done = self.bash(script, cwd=self.dir, GITHUB_ENV=str(self.dir / "env"))
            self.assertEqual(done.returncode, 0, (name, done.stderr))
            self.assertNotIn("docker pull", self.calls())

    def test_the_mirror_points_the_ci_tags_at_the_pinned_digests(self) -> None:
        self.stub("crane", f'[ "$1" != digest ] || echo {D1}')
        done = self.bash(step_script("base-images.yml", "mirror", "Copy the pinned digests whose tags differ"),
                         GHCR_IMAGE="ghcr.io/o/base")
        self.assertEqual(done.returncode, 0, done.stderr)
        pins = json.loads(self.PINS.read_text())
        for tag, digest in pins["digests"].items():
            self.assertIn(f"crane copy {pins['repository']}@{digest} ghcr.io/o/base:{tag}\n", self.calls())

    def test_the_rebuild_proposes_the_new_digests_and_moves_no_ci_tag(self) -> None:
        (self.dir / "digests").mkdir()
        for tag, digest in (("python-deps", D1), ("python-deps-slim", D2), ("runtime", D3)):
            (self.dir / "digests" / f"{tag}.digest").write_text(digest)
        self.stub("gh", f'for a in "$@"; do [[ "$a" != content=* ]] || printf %s "${{a#content=}}" > "{self.dir}/content"; done')
        self.stub("base64", 'python3 -c \'import base64,sys; print(base64.b64encode(open(sys.argv[1],"rb").read()).decode())\' "${@: -1}"')
        done = self.bash(step_script("base-images.yml", "propose", "Commit the new pins on a branch and open the pull request"),
                         GHCR_IMAGE="ghcr.io/o/base", GITHUB_REPOSITORY="o/r", GITHUB_RUN_ID="5", BASE_SHA="abc", RUN_URL="u")
        self.assertEqual(done.returncode, 0, done.stderr)
        new = json.loads(base64.b64decode((self.dir / "content").read_text()))
        self.assertEqual((new["repository"], new["digests"]),
                         ("ghcr.io/o/base", {"python-deps": D1, "python-deps-slim": D2, "runtime": D3}))
        self.assertIn("gh pr create", self.calls())
        # Nothing heavy runs on a pull request without this label, so the maintainer has to be told.
        self.assertIn("ci:full", self.calls())
        (build,) = [s for s in jobs("base-images.yml")["build"]["steps"] if s.get("name") == "Build and push"]
        self.assertIn("github.run_id", build["with"]["tags"])
        publish = step_script("base-images.yml", "publish", "Join the architectures of ${{ matrix.tag }}")
        self.assertIn('-t "${GHCR_IMAGE}:${TAG}"', publish)


if __name__ == "__main__":
    unittest.main()
