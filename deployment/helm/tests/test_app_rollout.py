"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

An upgrade must never leave the app without a Ready pod. With maxSurge 0 and maxUnavailable 1 the Deployment deletes the
only Ready pod of a one-pod app before its replacement exists, and the load balancer answers 503 until the new pod has
started (about 3 minutes on a cold node). The chart therefore always rolls with surge first (pipeshub-ai.appRollout),
whatever a profile or an operator's values file asks for, unless the app holds a ReadWriteOnce volume (a surge pod on
another node could never attach it, so the values are used as given). The EKS profile points the load balancer's health
check, for every target group, at the app's readiness path on port 3001. Renders the chart with helm (skipped when helm
is not on PATH).
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from test_node_logging import CHART, SECRETS

APP = "ci-pipeshub-ai"
READY_PATH = "/api/v1/health/ready"
TEMPLATE = "templates/deployment.yaml"


def docs(chart: Path, *args: str) -> list[dict[str, Any]]:
    out = subprocess.run(
        ["helm", "template", "ci", str(chart), *SECRETS, *args],
        check=True, capture_output=True, text=True,
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def strategy(chart: Path, *args: str) -> dict[str, Any]:
    app = next(d for d in docs(chart, *args) if d["kind"] == "Deployment" and d["metadata"]["name"] == APP)
    return app["spec"]["strategy"]["rollingUpdate"]


def is_zero(value: Any) -> bool:
    return str(value) in ("0", "0%", "None", "")


def assert_keeps_a_pod_ready(rolling: dict[str, Any]) -> None:
    """The invariant: no rollout can remove a pod before a new one is Ready."""
    if is_zero(rolling["maxSurge"]):
        raise AssertionError(f"maxSurge is {rolling['maxSurge']!r}: the old pod goes before the new one exists: {rolling}")
    if not is_zero(rolling["maxUnavailable"]):
        raise AssertionError(f"maxUnavailable is {rolling['maxUnavailable']!r}: a pod may go before the new one is Ready: {rolling}")


def notes(*args: str) -> str:
    """NOTES.txt as an install prints it, rendered by helm template (as test_netpol.notes does, with this file's values):
    `helm install --dry-run=client` still asks a cluster on Helm 3."""
    with tempfile.TemporaryDirectory() as tmp:
        chart = Path(tmp) / "chart"
        shutil.copytree(CHART, chart)
        text = (chart / "templates" / "NOTES.txt").read_text(encoding="utf-8")
        (chart / "templates" / "NOTES.txt").unlink()
        (chart / "templates" / "_zz_notes.tpl").write_text(
            '{{- define "zz.notes" -}}\n' + text + "\n{{- end }}\n", encoding="utf-8")
        (chart / "templates" / "zz-notes.yaml").write_text('notes: {{ include "zz.notes" . | toJson }}\n', encoding="utf-8")
        out = subprocess.run(["helm", "template", "ci", str(chart), *SECRETS, *args, "--show-only", "templates/zz-notes.yaml"],
                             check=True, capture_output=True, text=True).stdout
    return str(yaml.safe_load(out)["notes"])


def set_args(*pairs: str) -> list[str]:
    return [x for pair in pairs for x in ("--set", pair)]


# These cases mount no app volume (persistence off), as the EKS profile does, or a shared one (ReadWriteMany). ReadWriteOnce,
# which the chart allows only with one pod, keeps the values as given.
NO_DISK = ("persistence.enabled=false",)
RWX = ("persistence.enabled=true", "persistence.accessModes={ReadWriteMany}")
RWO = ("persistence.enabled=true", "persistence.accessModes={ReadWriteOnce}", "replicaCount=1")

# Every way the app's strategy has been asked for: the profiles, the old EKS override, and an operator's own file.
CASES = {
    "default": [],
    "eks profile": ["-f", str(CHART / "values-eks.yaml")],
    "eks single az": ["-f", str(CHART / "values-eks.yaml"), "-f", str(CHART / "values-eks-single-az.yaml")],
    "local": ["-f", str(CHART / "values-local.yaml")],
    "old eks override, 2 pods": set_args(
        *NO_DISK, "rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1", "replicaCount=2"),
    "old eks override, 1 pod": set_args(
        *NO_DISK, "rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1", "replicaCount=1"),
    "old eks override, 2 pods, shared volume": set_args(
        *RWX, "rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1", "replicaCount=2"),
    "old eks override, scaler owns count": set_args(
        *NO_DISK, "rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1", "autoscaling.enabled=true",
        "autoscaling.minReplicas=1", "autoscaling.maxReplicas=1"),
    "surge 0, unavailable 0": set_args(*NO_DISK, "rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=0"),
    "surge 0%": set_args(*NO_DISK, "rollingUpdate.maxSurge=0%", "rollingUpdate.maxUnavailable=0%"),
    "unavailable 25%": set_args(*NO_DISK, "rollingUpdate.maxUnavailable=25%"),
    "surge 1, unavailable 1": set_args(
        *NO_DISK, "rollingUpdate.maxSurge=1", "rollingUpdate.maxUnavailable=1", "replicaCount=1"),
    "surge null": set_args(*NO_DISK, "rollingUpdate.maxSurge=null", "rollingUpdate.maxUnavailable=null"),
    "rollingUpdate null": set_args(*NO_DISK, "rollingUpdate=null"),
}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class AppRollout(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_no_rendered_strategy_can_remove_a_pod_before_its_replacement_is_ready(self) -> None:
        for name, args in CASES.items():
            with self.subTest(name):
                assert_keeps_a_pod_ready(strategy(CHART, *args))

    def test_the_chart_default_and_the_eks_profile_roll_surge_first(self) -> None:
        for name in ("default", "eks profile", "eks single az"):
            with self.subTest(name):
                self.assertEqual(strategy(CHART, *CASES[name]), {"maxSurge": 1, "maxUnavailable": 0})

    def test_a_larger_surge_is_kept(self) -> None:
        self.assertEqual(
            strategy(CHART, *set_args(*NO_DISK, "rollingUpdate.maxSurge=2")), {"maxSurge": 2, "maxUnavailable": 0})
        self.assertEqual(
            strategy(CHART, *set_args(*NO_DISK, "rollingUpdate.maxSurge=50%")), {"maxSurge": "50%", "maxUnavailable": 0})

    def test_parsing_keeps_its_own_strategy(self) -> None:
        def parsing(*args: str) -> dict[str, Any]:
            dep = next(d for d in docs(CHART, *set_args("parsing.enabled=true", "config.internalRoutesPublicAccess=log"), *args)
                       if d["kind"] == "Deployment" and d["metadata"]["name"] == f"{APP}-parsing")
            return dep["spec"]["strategy"]["rollingUpdate"]
        # The EKS parsing group is sized to its node ceiling: a surge pod could not be placed, so it rolls in place.
        self.assertEqual(parsing("-f", str(CHART / "values-eks.yaml")), {"maxSurge": 0, "maxUnavailable": 1})
        # Empty: the top-level values as given, as before parsing had its own.
        self.assertEqual(parsing(*set_args("rollingUpdate.maxSurge=2", "rollingUpdate.maxUnavailable=1")),
                         {"maxSurge": 2, "maxUnavailable": 1})
        self.assertEqual(parsing(*set_args("parsing.rollingUpdate.maxSurge=1", "parsing.rollingUpdate.maxUnavailable=0")),
                         {"maxSurge": 1, "maxUnavailable": 0})

    def test_a_dind_claim_in_the_app_pod_keeps_the_values_as_given(self) -> None:
        # The DinD sidecar's existingClaim is a disk the app pod holds when the sidecar runs there (not broker mode).
        claim = ("sandbox.dind.enabled=true", "sandbox.dind.storage.existingClaim=docker-cache")
        given = ("rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1")
        self.assertEqual(strategy(CHART, *set_args(*NO_DISK, *claim, "config.sandboxMode=docker", *given)),
                         {"maxSurge": 0, "maxUnavailable": 1})
        # In broker mode the sidecar and its claim are in the broker pod: the app pod holds no disk and rolls surge-first.
        self.assertEqual(strategy(CHART, *set_args(*NO_DISK, *claim, "config.sandboxMode=broker", *given)),
                         {"maxSurge": 1, "maxUnavailable": 0})

    def test_zero_with_leading_zeros_is_zero(self) -> None:
        self.assertEqual(strategy(CHART, *set_args(*NO_DISK, "rollingUpdate.maxSurge=00%", "rollingUpdate.maxUnavailable=1")),
                         {"maxSurge": 1, "maxUnavailable": 0})
        self.assertEqual(strategy(CHART, *set_args(*NO_DISK, "rollingUpdate.maxSurge=25%", "rollingUpdate.maxUnavailable=00%")),
                         {"maxSurge": "25%", "maxUnavailable": 0})
        self.assertNotIn("maxUnavailable", notes(*set_args(*NO_DISK, "rollingUpdate.maxUnavailable=00%")))
        with tempfile.TemporaryDirectory() as tmp:
            decimal = Path(tmp) / "decimal.yaml"
            decimal.write_text("rollingUpdate:\n  maxSurge: 0.0\n  maxUnavailable: 1\n")
            self.assertEqual(strategy(CHART, *set_args(*NO_DISK), "-f", str(decimal)), {"maxSurge": 1, "maxUnavailable": 0})
        # The same zeros as text ("0.0" quoted in a values file, or --set-string) must not pass for a non-zero value.
        self.assertEqual(strategy(CHART, *set_args(*NO_DISK), "--set-string", "rollingUpdate.maxSurge=0.0",
                                  "--set-string", "rollingUpdate.maxUnavailable=0.00%"), {"maxSurge": 1, "maxUnavailable": 0})

    def test_one_pod_with_a_data_volume_keeps_the_values_as_given(self) -> None:
        # One pod with a data volume is how local blob storage runs, which the app allows only while one pod serves
        # (PIPESHUB_APP_MAX_REPLICAS): a forced surge would have two pods serve the same files. Its stop-first stays.
        given = ("rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1")
        self.assertEqual(strategy(CHART, *set_args(*RWX, "replicaCount=1", *given)), {"maxSurge": 0, "maxUnavailable": 1})
        self.assertNotIn("maxSurge", notes(*set_args(*RWX, "replicaCount=1", *given)))
        # unless it asks for nothing: the defaults roll surge-first
        self.assertEqual(strategy(CHART, *set_args(*RWX, "replicaCount=1")), {"maxSurge": 1, "maxUnavailable": 0})
        # two pods already share the volume, so the surge is forced as without one
        self.assertEqual(strategy(CHART, *set_args(*RWX, "replicaCount=2", *given)), {"maxSurge": 1, "maxUnavailable": 0})

    def test_a_claim_in_extra_volumes_keeps_the_values_as_given(self) -> None:
        # pipeshub-ai.appHoldsADisk: a persistentVolumeClaim in extraVolumes is a disk the app pod holds (any claim counts).
        given = ("rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1", "replicaCount=2")
        claim = ("extraVolumes[0].name=cache", "extraVolumes[0].persistentVolumeClaim.claimName=cache")
        self.assertEqual(strategy(CHART, *set_args(*NO_DISK, *claim, *given)), {"maxSurge": 0, "maxUnavailable": 1})

    def test_a_signed_zero_is_zero(self) -> None:
        for value in ("-0", "-0.0", "-0%", "+0", "+0%", "+0.0"):
            with self.subTest(value):
                self.assertEqual(strategy(CHART, *set_args(*NO_DISK, "replicaCount=2"), "--set-string",
                                          f"rollingUpdate.maxSurge={value}"), {"maxSurge": 1, "maxUnavailable": 0})
        with tempfile.TemporaryDirectory() as tmp:
            signed = Path(tmp) / "signed.yaml"
            signed.write_text("rollingUpdate:\n  maxSurge: -0.0\n  maxUnavailable: 1\n")
            self.assertEqual(strategy(CHART, *set_args(*NO_DISK, "replicaCount=2"), "-f", str(signed)),
                             {"maxSurge": 1, "maxUnavailable": 0})

    def test_the_app_is_told_how_many_pods_a_rollout_can_run_at_once(self) -> None:
        # The connectors service's start-up sweep takes a sync no live pod holds for one a crash left behind: during a surge
        # the old pod still runs, so the count includes the surge pods (a percentage of the most pods, rounded up).
        def app_env(*args: str) -> dict[str, str]:
            app = next(d for d in docs(CHART, *args) if d["kind"] == "Deployment" and d["metadata"]["name"] == APP)
            return {e["name"]: e.get("value") for e in app["spec"]["template"]["spec"]["containers"][0]["env"]}

        for name, args, replicas, pods in (
            ("old eks override, 1 pod", CASES["old eks override, 1 pod"], "1", "2"),
            ("default surge, 1 pod", set_args(*NO_DISK, "replicaCount=1"), "1", "2"),
            ("surge 2, 3 pods", set_args(*NO_DISK, "replicaCount=3", "rollingUpdate.maxSurge=2"), "3", "5"),
            ("surge 25%, 3 pods", set_args(*NO_DISK, "replicaCount=3", "rollingUpdate.maxSurge=25%"), "3", "4"),
            ("range up to 5, surge 50%", set_args(*NO_DISK, "replicaRange.min=1", "replicaRange.max=5",
                                                  "rollingUpdate.maxSurge=50%"), "5", "8"),
            ("stop-first kept for a disk", set_args(*RWO, "rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1"),
             "1", "1"),
        ):
            with self.subTest(name):
                env = app_env(*args)
                # The local blob storage guard reads only the release's own count, never the surge.
                self.assertEqual(env["PIPESHUB_APP_MAX_REPLICAS"], replicas)
                self.assertEqual(env["PIPESHUB_APP_MAX_PODS"], pods)

    def test_a_readwriteonce_volume_keeps_the_values_as_given(self) -> None:
        # A surge pod on another node cannot attach the disk the old pod holds: forcing surge would stall the rollout.
        # The release-the-disk-first strategy stays available, and empty values take the defaults.
        self.assertEqual(
            strategy(CHART, *set_args(*RWO, "rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1")),
            {"maxSurge": 0, "maxUnavailable": 1})
        self.assertEqual(strategy(CHART, *set_args(*RWO)), {"maxSurge": 1, "maxUnavailable": 0})
        self.assertEqual(
            strategy(CHART, *set_args(*RWO, "rollingUpdate.maxSurge=null", "rollingUpdate.maxUnavailable=null")),
            {"maxSurge": 1, "maxUnavailable": 0})

    def test_the_invariant_itself_rejects_the_outage_strategy(self) -> None:
        for bad in ({"maxSurge": 0, "maxUnavailable": 1}, {"maxSurge": "0%", "maxUnavailable": 0},
                    {"maxSurge": 1, "maxUnavailable": 1}, {"maxSurge": 1, "maxUnavailable": "25%"}):
            with self.subTest(bad), self.assertRaises(AssertionError):
                assert_keeps_a_pod_ready(bad)

    # Negative control: the template as it was before the helper (the values copied through) must fail the invariant,
    # or the test above could not catch the regression it is for.
    def test_mutant_that_copies_the_values_through_is_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mutant = Path(tmp) / "chart"
            shutil.copytree(CHART, mutant)
            path = mutant / TEMPLATE
            text = path.read_text()
            helper_block = '{{- $rollout := include "pipeshub-ai.appRollout" . | fromJson }}'
            self.assertIn(helper_block, text)
            text = text.replace(helper_block, "").replace("$rollout.maxSurge", ".Values.rollingUpdate.maxSurge")
            text = text.replace("$rollout.maxUnavailable", ".Values.rollingUpdate.maxUnavailable")
            path.write_text(text)
            rolling = strategy(mutant, *CASES["old eks override, 1 pod"])
            self.assertEqual(rolling, {"maxSurge": 0, "maxUnavailable": 1})
            with self.assertRaises(AssertionError):
                assert_keeps_a_pod_ready(rolling)

    def test_notes_say_when_the_values_were_overridden_and_stay_quiet_otherwise(self) -> None:
        surge = "rollingUpdate.maxSurge (0) is replaced by 1"
        unavailable = "rollingUpdate.maxUnavailable (1) is replaced by 0"
        both = notes(*CASES["old eks override, 2 pods"])
        self.assertIn(surge, both)
        self.assertIn(unavailable, both)
        # Only the value that was replaced is named: a kept surge of 2 is not reported as 0.
        kept_surge = notes(*set_args(*NO_DISK, "rollingUpdate.maxSurge=2", "rollingUpdate.maxUnavailable=1"))
        self.assertIn(unavailable, kept_surge)
        self.assertNotIn("maxSurge", kept_surge)
        only_surge = notes(*set_args(*NO_DISK, "rollingUpdate.maxSurge=0%"))
        self.assertIn("rollingUpdate.maxSurge (0%) is replaced by 1", only_surge)
        self.assertNotIn("maxUnavailable", only_surge)
        for quiet in ([], CASES["eks profile"],
                      set_args(*RWO, "rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1")):  # used as given
            with self.subTest(quiet=quiet):
                self.assertNotIn("surge-first", notes(*quiet))


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class EksIngressHealth(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def rendered(self, *args: str) -> tuple[dict[str, str], str]:
        """The Ingress annotations and the app's readiness probe path, from the EKS profile plus args."""
        out = docs(CHART, "-f", str(CHART / "values-eks.yaml"), *args)
        ingress = next(d for d in out if d["kind"] == "Ingress")
        app = next(d for d in out if d["kind"] == "Deployment" and d["metadata"]["name"] == APP)
        main = next(c for c in app["spec"]["template"]["spec"]["containers"] if c["name"] == "pipeshub-ai")
        return ingress["metadata"]["annotations"], main["readinessProbe"]["httpGet"]["path"]

    def annotations(self, *args: str) -> dict[str, str]:
        return self.rendered(*args)[0]

    def test_the_load_balancer_checks_the_readiness_route_and_marks_a_target_healthy_quickly(self) -> None:
        a = self.annotations()
        self.assertEqual(a["alb.ingress.kubernetes.io/healthcheck-interval-seconds"], "10")
        self.assertEqual(a["alb.ingress.kubernetes.io/healthy-threshold-count"], "2")

    def test_the_health_check_path_is_the_kubelets_readiness_path_for_the_image(self) -> None:
        # The profile pins an image tag; an image without the ready route must not be probed on it (its SPA fallback
        # answers 200, or its JSON 404 marks every target unhealthy).
        default_caps = "image.capabilities=sandbox-broker\\,secret-key-file\\,agent-harness"
        for args, expected in ((["--set", default_caps], "/api/v1/health"),
                               (["--set", default_caps + "\\,ready-probes"], READY_PATH)):
            with self.subTest(args=args):
                a, probe = self.rendered(*args)
                self.assertEqual(probe, expected)
                self.assertEqual(a["alb.ingress.kubernetes.io/healthcheck-path"], probe)

    def test_every_target_group_is_checked_on_the_app_port(self) -> None:
        # The connector's 8088 target group has no route at the app's path; it is checked on the same pod's 3001,
        # or a readiness gate for it would never pass once the namespace is labelled.
        self.assertEqual(self.annotations()["alb.ingress.kubernetes.io/healthcheck-port"], "3001")

    def test_instance_targets_keep_the_controllers_port(self) -> None:
        # With instance targets the ALB checks a node port: 3001 would name a port no node serves.
        a = self.annotations("--set-string", "ingress.annotations.alb\\.ingress\\.kubernetes\\.io/target-type=instance")
        self.assertNotIn("alb.ingress.kubernetes.io/healthcheck-port", a)
        self.assertEqual(a["alb.ingress.kubernetes.io/healthcheck-path"], "/api/v1/health")

    def test_an_annotation_set_by_the_operator_wins(self) -> None:
        a = self.annotations(
            "--set-string", "ingress.annotations.alb\\.ingress\\.kubernetes\\.io/healthcheck-path=/custom",
            "--set-string", "ingress.annotations.alb\\.ingress\\.kubernetes\\.io/healthcheck-port=traffic-port")
        self.assertEqual(a["alb.ingress.kubernetes.io/healthcheck-path"], "/custom")
        self.assertEqual(a["alb.ingress.kubernetes.io/healthcheck-port"], "traffic-port")

    def test_off_unless_asked_for(self) -> None:
        out = docs(CHART, *set_args("ingress.enabled=true", "ingress.className=alb"))
        ingress = next(d for d in out if d["kind"] == "Ingress")
        a = ingress["metadata"].get("annotations") or {}
        self.assertNotIn("alb.ingress.kubernetes.io/healthcheck-path", a)
        self.assertNotIn("alb.ingress.kubernetes.io/healthcheck-port", a)

    def test_the_other_eks_annotations_are_kept(self) -> None:
        a = self.annotations()
        self.assertEqual(a["alb.ingress.kubernetes.io/target-type"], "ip")
        self.assertEqual(a["alb.ingress.kubernetes.io/scheme"], "internet-facing")

    def test_the_path_is_the_one_the_app_serves_for_readiness(self) -> None:
        root = Path(__file__).resolve().parents[3] / "backend/nodejs/apps/src"
        route = (root / "modules/tokens_manager/routes/health-ready.route.ts").read_text()
        self.assertIn(f"HEALTH_READY_PATH = '{READY_PATH}'", route)
        self.assertIn("HEALTH_READY_PATH", (root / "app.ts").read_text())


if __name__ == "__main__":
    unittest.main()
