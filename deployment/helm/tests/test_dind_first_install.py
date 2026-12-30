"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'  (needs helm on PATH; check_chart.sh runs it)

A first install with sandbox.dind.enabled=true and config.sandboxMode left empty is refused: on the default profile it
would run the privileged Docker daemon inside the application pod without anyone having chosen that. Upgrades, and
renders that cannot see the cluster (`helm template`, GitOps), keep rendering what they did (ADR-OPS-07).

The check asks the cluster through lookup, so it is tested through chart_probe.py, which answers those reads from values
and renders the whole chart (a check that is not wired into the chart fails here).
"""

from __future__ import annotations

import shutil
import subprocess
import unittest
from typing import Any

import yaml

from chart_probe import probe_chart, render as probe_render
from test_node_logging import APP, CHART

REFUSAL = "would run the PRIVILEGED Docker daemon inside the application pod"
CLUSTER = ["--set", "probe.cluster=true"]


def app_containers(stdout: str) -> set[str]:
    app = next(d for d in yaml.safe_load_all(stdout)
               if d and d["kind"] == "Deployment" and d["metadata"]["name"] == APP)
    return {c["name"] for c in app["spec"]["template"]["spec"]["containers"]}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class DindInTheAppPodIsAChoice(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    # chart_probe's values turn sandbox.dind.enabled on and leave config.sandboxMode empty.
    def render(self, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        with probe_chart() as chart:
            return probe_render(chart, *args, **kwargs)

    def assert_refused(self, *args: str) -> None:
        done = self.render(*CLUSTER, *args)
        self.assertNotEqual(done.returncode, 0, "rendered:\n" + done.stdout[-200:])
        for phrase in (REFUSAL, "--set hardened=true", "--set config.sandboxMode=broker",
                       "--set config.sandboxMode=docker", "Nothing was installed"):
            self.assertIn(phrase, done.stderr)

    def assert_daemon_in_app_pod(self, want: bool, *args: str, **kwargs: Any) -> None:
        done = self.render(*args, **kwargs)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual("dind" in app_containers(done.stdout), want)

    def test_a_first_install_that_chose_no_mode_is_refused(self) -> None:
        self.assert_refused()
        self.assert_refused("--set", "hardened=false")
        self.assert_refused("--set-string", "config.sandboxMode= ")

    def test_the_eks_preset_is_refused_too(self) -> None:
        self.assert_refused("-f", str(CHART / "values-eks.yaml"), "--set", "ingress.enabled=false")

    def test_an_image_without_the_broker_still_needs_the_choice(self) -> None:
        # hardened falls back to docker for such an image, so the daemon would land in the app pod all the same.
        self.assert_refused("--set", "hardened=true", "--set", "image.capabilities=none")

    def test_the_broker_keeps_the_daemon_out_of_the_app_pod(self) -> None:
        self.assert_daemon_in_app_pod(False, *CLUSTER, "--set", "hardened=true")
        self.assert_daemon_in_app_pod(False, *CLUSTER, "--set", "config.sandboxMode=broker")

    def test_an_explicit_docker_mode_is_accepted(self) -> None:
        self.assert_daemon_in_app_pod(True, *CLUSTER, "--set", "config.sandboxMode=docker")

    def test_an_existing_release_is_left_alone(self) -> None:
        self.assert_daemon_in_app_pod(True, *CLUSTER, upgrade=True)
        # `helm template --dry-run=server` of an installed release reads the cluster but does not say it is an upgrade.
        self.assert_daemon_in_app_pod(True, *CLUSTER, "--set", "probe.liveReplicas=2")
        # Whoever renders it may be allowed to get that Deployment and not to list Deployments.
        self.assert_daemon_in_app_pod(True, "--set", "probe.noList=true", "--set", "probe.liveReplicas=2")

    def test_a_render_without_the_cluster_is_left_alone(self) -> None:
        self.assert_daemon_in_app_pod(True)


if __name__ == "__main__":
    unittest.main()
