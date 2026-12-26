"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

A rolling update of the app must not drop availability. A starting app pod holds its node's CPU at its
limit (about 3 CPU, four times its request) for up to ~135 s. If the new pod lands beside the pod that is still
serving, that pod's liveness probe times out and it is restarted, which costs the same burst again.

The chart therefore (1) places a replacement away from the survivor, counting only live pods, (2) never lets a
starved probe answer restart a pod within the measured burst, and (3) keeps surge-first rolling as the default.
"""

import shutil
import subprocess
import unittest

from test_node_logging import CHART, app_container, render

# Longest measured startup burst at the CPU limit (kubectl top samples, 15 s windows, of a starting app pod).
STARTUP_BURST_SECONDS = 135


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class RolloutAvailability(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_liveness_outlasts_the_startup_burst_of_a_neighbour(self) -> None:
        probe = app_container(render())["livenessProbe"]
        tolerated = probe["periodSeconds"] * (probe["failureThreshold"] - 1) + probe["timeoutSeconds"]
        self.assertGreaterEqual(tolerated, STARTUP_BURST_SECONDS, probe)
        self.assertGreaterEqual(probe["timeoutSeconds"], 10, probe)

    def test_readiness_leaves_the_service_before_liveness_would_restart(self) -> None:
        # A starved pod may leave the Service before the burst ends (readiness tolerates less than STARTUP_BURST_SECONDS):
        # that is intended. It stops taking traffic and is not restarted; availability through it comes from a second Ready
        # pod or, with one replica, from rolling surge-first (the old pod serves until the new one is Ready).
        container = app_container(render())
        def tolerated(probe):
            return probe["periodSeconds"] * (probe["failureThreshold"] - 1) + probe["timeoutSeconds"]
        self.assertLess(tolerated(container["readinessProbe"]), tolerated(container["livenessProbe"]))

    def test_no_spread_while_the_app_pod_holds_a_disk_one_node_attaches(self) -> None:
        # A replacement steered to another node would wait for the ReadWriteOnce disk the old pod holds.
        def placement(*sets):
            spec = render(*[x for s in sets for x in ("--set", s)])["spec"]["template"]["spec"]
            return spec.get("affinity"), spec.get("topologySpreadConstraints")
        rwo = placement("persistence.enabled=true", "persistence.accessModes={ReadWriteOnce}", "replicaCount=1")
        self.assertEqual(rwo, (None, None))
        claim = placement("persistence.enabled=false", "sandbox.dind.enabled=true", "config.sandboxMode=docker",
                          "sandbox.dind.storage.existingClaim=cache")
        self.assertEqual(claim, (None, None))
        for key in ("volumes", "extraVolumes"):
            extra = placement("persistence.enabled=false", f"{key}[0].name=cache", f"{key}[0].persistentVolumeClaim.claimName=cache")
            self.assertEqual(extra, (None, None), key)
        shared = placement("persistence.enabled=true", "persistence.accessModes={ReadWriteMany}")
        self.assertIsNotNone(shared[0])
        self.assertIsNotNone(shared[1])

    # Detection is bounded by the probe (period x failures); completing the restart is bounded by the kubelet, which sends
    # SIGKILL when terminationGracePeriodSeconds ends whether or not the process handles SIGTERM. Both are asserted.
    DETECTION_LIMIT = 300
    RESTART_COMPLETION_LIMIT = 600

    def assert_restart_bounds(self, deployment: dict) -> None:
        probe = app_container(deployment)["livenessProbe"]
        detection = probe["periodSeconds"] * probe["failureThreshold"]
        grace = deployment["spec"]["template"]["spec"]["terminationGracePeriodSeconds"]
        self.assertLessEqual(detection, self.DETECTION_LIMIT, probe)
        self.assertLessEqual(detection + grace, self.RESTART_COMPLETION_LIMIT, (detection, grace))

    def test_a_hung_process_is_detected_in_five_minutes_and_gone_within_ten(self) -> None:
        self.assert_restart_bounds(render())

    def test_the_restart_bound_counts_the_termination_grace(self) -> None:
        with self.assertRaises(AssertionError):
            self.assert_restart_bounds(render("--set", "terminationGracePeriodSeconds=900"))

    def test_startup_stays_covered_by_the_startup_probe_not_liveness(self) -> None:
        container = app_container(render())
        self.assertIn("startupProbe", container)

    def test_replacement_pod_is_spread_by_a_rule_that_ignores_terminating_pods(self) -> None:
        spec = render()["spec"]["template"]["spec"]
        spread = spec["topologySpreadConstraints"]
        self.assertEqual(len(spread), 1)
        rule = spread[0]
        self.assertEqual(rule["topologyKey"], "kubernetes.io/hostname")
        self.assertEqual(rule["whenUnsatisfiable"], "ScheduleAnyway")  # never leaves a pod Pending
        self.assertEqual(rule["maxSkew"], 1)
        self.assertEqual(rule["labelSelector"]["matchLabels"]["app.kubernetes.io/component"], "main")
        self.assertIn("podAntiAffinity", spec["affinity"])

    def test_spread_counts_only_this_releases_app_pods(self) -> None:
        deployment = render()
        spec = deployment["spec"]["template"]["spec"]
        selector = spec["topologySpreadConstraints"][0]["labelSelector"]["matchLabels"]
        anti = spec["affinity"]["podAntiAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"][0]
        self.assertEqual(selector, anti["podAffinityTerm"]["labelSelector"]["matchLabels"])
        self.assertIn("app.kubernetes.io/instance", selector)  # without the release it counts another release's pods
        pod_labels = deployment["spec"]["template"]["metadata"]["labels"]
        self.assertLessEqual(selector.items(), pod_labels.items())

    def test_spread_can_be_turned_off_and_an_explicit_affinity_wins(self) -> None:
        off = render("--set", "spreadAcrossNodes=false")["spec"]["template"]["spec"]
        self.assertNotIn("topologySpreadConstraints", off)
        self.assertNotIn("affinity", off)
        own = render(
            "--set", "affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms[0]"
            ".matchExpressions[0].key=x",
            "--set", "affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms[0]"
            ".matchExpressions[0].operator=Exists",
        )["spec"]["template"]["spec"]
        self.assertNotIn("topologySpreadConstraints", own)
        self.assertNotIn("podAntiAffinity", own["affinity"])

    def test_default_rolling_update_adds_a_pod_before_removing_one(self) -> None:
        strategy = render()["spec"]["strategy"]["rollingUpdate"]
        self.assertEqual((strategy["maxSurge"], strategy["maxUnavailable"]), (1, 0))


if __name__ == "__main__":
    unittest.main()
