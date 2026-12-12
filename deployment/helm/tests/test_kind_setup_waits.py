"""The kind setup script must wait only for workloads the chart really renders.

It once waited on a hard-coded `deployment/<release>-mongodb` after the chart
moved MongoDB to a StatefulSet, so every install died with NotFound. This test
renders the chart with the script's own arguments, builds a fake cluster from
that output (a `kubectl` stub that knows exactly those workloads), runs the
script's real "wait for infrastructure" section against it, and fails if that
section waits for anything the chart does not deploy or skips a store.

Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'
Needs helm and PyYAML (check_chart.sh provides both; CI fails if helm is missing).
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

HELM_DIR = Path(__file__).resolve().parent.parent
CHART = HELM_DIR / "pipeshub-ai"
SCRIPT = HELM_DIR / "local-setup-kind-cluster.sh"
LIB = HELM_DIR / "scripts" / "wait-for-release.sh"
RELEASE = "pipeshub-ai"
NAMESPACE = "pipeshub-local"
STORES = {"mongodb", "redis-master", "kafka", "zookeeper", "neo4j", "qdrant"}

SECRETS = [
    "--set", "secretKey=x", "--set", "mongodb.auth.rootPassword=x",
    "--set", "mongodb.auth.usernames[0]=pipeshub", "--set", "mongodb.auth.passwords[0]=x",
    "--set", "mongodb.auth.databases[0]=pipeshub", "--set", "redis.auth.password=x",
    "--set", "neo4j.auth.password=x", "--set", "qdrant.apiKey=x",
]

# A fake `kubectl`: `get` lists the workloads in $FAKE_LISTING, `rollout status`
# succeeds only for a target in $FAKE_EXISTING and records every call.
KUBECTL = r"""#!/usr/bin/env bash
echo "$*" >>"$FAKE_CALLS"
case "$1" in
  get) cat "$FAKE_LISTING" ;;
  rollout)
    target="$3"
    if grep -qxF "$target" "$FAKE_EXISTING"; then echo "$target successfully rolled out"; exit 0; fi
    echo "Error from server (NotFound): ${target%%/*}s.apps \"${target#*/}\" not found" >&2; exit 1 ;;
  *) exit 0 ;;
esac
"""

# The wait step as the script runs it, from its echo to the next step's echo.
START = 'echo "Waiting for infrastructure services to become ready..."'
END = 'echo "Infrastructure is ready.'


def render(*extra: str) -> list[dict]:
    if shutil.which("helm") is None:
        if os.environ.get("CI"):
            raise AssertionError("helm is required in CI")
        raise unittest.SkipTest("helm not installed")
    out = subprocess.run(
        ["helm", "template", RELEASE, str(CHART), "-f", str(CHART / "values-local.yaml"),
         *SECRETS, "--set", "replicaCount=0", *extra],
        check=True, capture_output=True, text=True,
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def wait_section() -> str:
    text = SCRIPT.read_text()
    return text[text.index(START): text.index(END)]


class KindSetupWaits(unittest.TestCase):
    def run_section(self, docs: list[dict]) -> tuple[int, list[str], str]:
        workloads = [d for d in docs if d["kind"] in ("Deployment", "StatefulSet")
                     and d["metadata"].get("labels", {}).get("app.kubernetes.io/instance") == RELEASE]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "bin").mkdir()
            kubectl = tmp_dir / "bin" / "kubectl"
            kubectl.write_text(KUBECTL)
            kubectl.chmod(0o755)
            (tmp_dir / "listing").write_text("".join(
                f"{d['kind']}/{d['metadata']['name']} "
                f"{d['metadata'].get('labels', {}).get('pipeshub.ai/workload', '')}\n"
                for d in workloads))
            (tmp_dir / "existing").write_text("".join(
                f"{d['kind'].lower()}/{d['metadata']['name']}\n" for d in workloads))
            (tmp_dir / "calls").write_text("")
            harness = (f'set -euo pipefail\nRELEASE_NAME={RELEASE}\nNAMESPACE={NAMESPACE}\n'
                       f'[ -f "{LIB}" ] && source "{LIB}"\n{wait_section()}')
            proc = subprocess.run(
                ["bash", "-c", harness],
                env={**os.environ, "PATH": f"{tmp_dir / 'bin'}:{os.environ['PATH']}",
                     "FAKE_LISTING": str(tmp_dir / "listing"), "FAKE_EXISTING": str(tmp_dir / "existing"),
                     "FAKE_CALLS": str(tmp_dir / "calls")},
                capture_output=True, text=True,
            )
            calls = (tmp_dir / "calls").read_text().splitlines()
        return proc.returncode, calls, proc.stderr

    def assert_waits_for_stores(self, docs: list[dict]) -> None:
        code, calls, err = self.run_section(docs)
        self.assertEqual(code, 0, f"the wait step failed:\n{err}")
        waited = {c.split()[2] for c in calls if c.startswith("rollout status")}
        expected_stores = {f"{d['kind'].lower()}/{d['metadata']['name']}" for d in docs
                           if d["kind"] in ("Deployment", "StatefulSet")
                           and d["metadata"]["name"].removeprefix(f"{RELEASE}-") in STORES}
        self.assertEqual({t.split("/")[1].removeprefix(f"{RELEASE}-") for t in expected_stores}, STORES,
                         "the chart no longer renders every store this test knows about")
        self.assertTrue(expected_stores <= waited, f"stores not waited for: {sorted(expected_stores - waited)}")
        self.assertNotIn(f"deployment/{RELEASE}", waited, "the application is deployed in the next step")
        self.assertNotIn("deployment/pipeshub-ai-parsing", waited)

    def test_waits_for_every_store_the_chart_renders(self) -> None:
        self.assert_waits_for_stores(render())

    def test_parsing_pool_is_left_to_the_app_step(self) -> None:
        self.assert_waits_for_stores(render("--set", "parsing.enabled=true"))

    def test_a_listing_failure_stops_the_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kubectl = Path(tmp) / "kubectl"
            kubectl.write_text("#!/usr/bin/env bash\nexit 1\n")
            kubectl.chmod(0o755)
            proc = subprocess.run(
                ["bash", "-c", f'set -euo pipefail\nsource "{LIB}"\nwait_for_release_infra r ns 1m'],
                env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"}, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)

    def test_a_store_that_never_rolls_out_stops_the_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kubectl = Path(tmp) / "kubectl"
            kubectl.write_text('#!/usr/bin/env bash\n[ "$1" = get ] && { echo "StatefulSet/x "; exit 0; }\nexit 1\n')
            kubectl.chmod(0o755)
            proc = subprocess.run(
                ["bash", "-c", f'set -euo pipefail\nsource "{LIB}"\nwait_for_release_infra r ns 1m'],
                env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"}, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)


    def test_final_readiness_ignores_a_terminating_pod_of_an_old_revision(self) -> None:
        # After helm upgrade the old parsing pod stays Terminating (never Ready). A fake cluster whose
        # `kubectl wait` over all pods times out on it, as the real one did, while rollout status is
        # judged on the current revision and succeeds.
        docs = render("--set", "parsing.enabled=true")
        text = SCRIPT.read_text()
        section = text[text.index('echo "Verifying pod readiness..."'): text.index('echo "All release pods are Ready."')]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "bin").mkdir()
            kubectl = tmp_dir / "bin" / "kubectl"
            kubectl.write_text(KUBECTL.replace(
                "  rollout)",
                '  wait) echo "timed out waiting for the condition on pods/pipeshub-ai-parsing-old-0" >&2; exit 1 ;;\n  rollout)'))
            kubectl.chmod(0o755)
            workloads = [d for d in docs if d["kind"] in ("Deployment", "StatefulSet")
                         and d["metadata"].get("labels", {}).get("app.kubernetes.io/instance") == RELEASE]
            (tmp_dir / "listing").write_text("".join(
                f"{d['kind']}/{d['metadata']['name']} {d['metadata'].get('labels', {}).get('pipeshub.ai/workload', '')}\n"
                for d in workloads))
            (tmp_dir / "existing").write_text("".join(
                f"{d['kind'].lower()}/{d['metadata']['name']}\n" for d in workloads))
            (tmp_dir / "calls").write_text("")
            harness = (f'set -euo pipefail\nRELEASE_NAME={RELEASE}\nNAMESPACE={NAMESPACE}\n'
                       f'[ -f "{LIB}" ] && source "{LIB}"\n{section}')
            proc = subprocess.run(
                ["bash", "-c", harness],
                env={**os.environ, "PATH": f"{tmp_dir / 'bin'}:{os.environ['PATH']}",
                     "FAKE_LISTING": str(tmp_dir / "listing"), "FAKE_EXISTING": str(tmp_dir / "existing"),
                     "FAKE_CALLS": str(tmp_dir / "calls")},
                capture_output=True, text=True)
            calls = (tmp_dir / "calls").read_text().splitlines()
        self.assertEqual(proc.returncode, 0, f"readiness failed on a terminating old pod:\n{proc.stderr}")
        waited = {c.split()[2] for c in calls if c.startswith("rollout status")}
        self.assertIn(f"deployment/{RELEASE}", waited, "the app must be part of the final readiness check")
        self.assertIn(f"deployment/{RELEASE}-parsing", waited)
        self.assertFalse([c for c in calls if c.startswith("wait")], "no all-pods kubectl wait")


if __name__ == "__main__":
    unittest.main()
