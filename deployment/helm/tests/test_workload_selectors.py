"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

No workload's selector may match another workload's pods, and the app Deployment's selector names its component.

- WS-1: for every rendered variant, no Deployment or StatefulSet selector matches the pod labels of any other
  workload. (The app Deployment once selected only `name` and `instance`, which the store pods share, so
  `kubectl exec deploy/<release>` could land in Redis and a CPU or memory autoscaling target would have averaged the
  store pods in.)
- WS-2: each Service and PodDisruptionBudget selects the pods of exactly one workload.
- WS-3: the app Deployment selects `app.kubernetes.io/component: main` and its pods carry it.
- WS-4: the one-time selector migration (a pre-upgrade hook that deletes the old Deployment with --cascade=orphan) is
  not rendered by default (a lookup finds nothing under `helm template`), is rendered when forced, touches only the app
  Deployment, and is off with selectorMigration.enabled=false.
"""

import shutil
import subprocess
import unittest
from typing import Any

import yaml

from test_node_logging import APP, CHART
from test_operator_settings import BASE, VARIANTS

EXTRA = {
    "local": ["-f", "values-local.yaml"],
    "local-parsing": ["-f", "values-local.yaml", "--set", "parsing.enabled=true", "--set", "hardened=true"],
    "local-etcd-broker": ["-f", "values-local.yaml", "--set", "etcd.enabled=true", "--set", "config.kvStoreType=etcd",
                          "--set", "config.sandboxMode=broker", "--set", "sandbox.dind.enabled=true"],
}
WORKLOADS = ("Deployment", "StatefulSet")


def render(*args: str) -> list[dict[str, Any]]:
    out = subprocess.run(
        ["helm", "template", "ci", ".", *BASE, *args], check=True, capture_output=True, text=True, cwd=CHART,
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def selects(selector: dict[str, str], labels: dict[str, str]) -> bool:
    return bool(selector) and all(labels.get(k) == v for k, v in selector.items())


def workloads(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [d for d in docs if d["kind"] in WORKLOADS]


def pod_labels(workload: dict[str, Any]) -> dict[str, str]:
    return workload["spec"]["template"]["metadata"].get("labels", {})


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class WorkloadSelectors(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rendered = {name: render(*args) for name, args in {**VARIANTS, **EXTRA}.items()}

    def test_ws1_no_selector_matches_another_workloads_pods(self) -> None:
        for name, docs in self.rendered.items():
            ws = workloads(docs)
            self.assertGreaterEqual(len(ws), 2, name)
            for a in ws:
                selector = a["spec"]["selector"].get("matchLabels", {})
                for b in ws:
                    if a is b:
                        continue
                    self.assertFalse(
                        selects(selector, pod_labels(b)),
                        f"{name}: {a['kind']}/{a['metadata']['name']} selector {selector} also selects "
                        f"{b['kind']}/{b['metadata']['name']} pods {pod_labels(b)}",
                    )

    def test_ws1b_each_selector_selects_its_own_pods(self) -> None:
        for name, docs in self.rendered.items():
            for w in workloads(docs):
                self.assertTrue(
                    selects(w["spec"]["selector"].get("matchLabels", {}), pod_labels(w)),
                    f"{name}: {w['metadata']['name']} selector does not select its own pods",
                )

    def test_ws2_services_and_budgets_select_one_workload(self) -> None:
        for name, docs in self.rendered.items():
            ws = workloads(docs)
            for d in docs:
                if d["kind"] == "Service":
                    selector = d["spec"].get("selector") or {}
                elif d["kind"] == "PodDisruptionBudget":
                    selector = d["spec"]["selector"].get("matchLabels", {})
                else:
                    continue
                # The vendored Bitnami subcharts' own Services (Redis' headless one spans its master and replicas) are theirs.
                if selector.get("app.kubernetes.io/name") != "pipeshub-ai":
                    continue
                hit = [w["metadata"]["name"] for w in ws if selects(selector, pod_labels(w))]
                self.assertLessEqual(
                    len(hit), 1, f"{name}: {d['kind']}/{d['metadata']['name']} selects the pods of {hit}",
                )

    def test_ws3_app_deployment_names_its_component(self) -> None:
        for name, docs in self.rendered.items():
            app = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == APP)
            self.assertEqual(app["spec"]["selector"]["matchLabels"].get("app.kubernetes.io/component"), "main", name)
            self.assertEqual(pod_labels(app).get("app.kubernetes.io/component"), "main", name)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class SelectorMigration(unittest.TestCase):
    HOOKS = ("Job", "Role", "RoleBinding", "ServiceAccount")

    def migration(self, *args: str) -> list[dict[str, Any]]:
        return [d for d in render("-f", "values-local.yaml", *args)
                if d["metadata"]["name"].endswith("-selector-migration")]

    def test_ws4_not_rendered_without_a_live_old_deployment(self) -> None:
        self.assertEqual(self.migration(), [])

    def test_ws4_disabled_renders_nothing_even_when_forced(self) -> None:
        self.assertEqual(self.migration("--set", "selectorMigration.force=true",
                                        "--set", "selectorMigration.enabled=false"), [])

    def test_ws4_forced_hook_orphans_only_the_app_deployment(self) -> None:
        docs = self.migration("--set", "selectorMigration.force=true", "--set", "networkPolicy.enabled=true")
        kinds = {d["kind"] for d in docs}
        self.assertTrue(set(self.HOOKS) <= kinds, kinds)
        for d in docs:
            ann = d["metadata"]["annotations"]
            self.assertEqual(ann["helm.sh/hook"], "pre-upgrade", d["kind"])
            self.assertIn("hook-succeeded", ann["helm.sh/hook-delete-policy"], d["kind"])
        job = next(d for d in docs if d["kind"] == "Job")
        container = job["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["args"][:3], ["delete", "deployment", APP])
        self.assertIn("--cascade=orphan", container["args"])
        self.assertRegex(container["image"], r"@sha256:[0-9a-f]{64}$")
        role = next(d for d in docs if d["kind"] == "Role")
        self.assertEqual(len(role["rules"]), 1)
        self.assertEqual(role["rules"][0]["resourceNames"], [APP])
        self.assertEqual(role["rules"][0]["resources"], ["deployments"])
        self.assertNotIn("create", role["rules"][0]["verbs"])
        self.assertIn("NetworkPolicy", kinds)

    def test_ws4_the_hook_image_follows_the_mirror(self) -> None:
        docs = self.migration("--set", "selectorMigration.force=true", "--set", "global.imageRegistry=mirror.internal:5000",
                              "--set", "global.security.allowInsecureImages=true")
        job = next(d for d in docs if d["kind"] == "Job")
        self.assertTrue(job["spec"]["template"]["spec"]["containers"][0]["image"].startswith("mirror.internal:5000/kubectl:"))


if __name__ == "__main__":
    unittest.main()
