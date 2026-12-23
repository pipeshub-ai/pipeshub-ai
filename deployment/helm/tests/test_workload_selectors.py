"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The app Deployment's selector is `app.kubernetes.io/name` and `app.kubernetes.io/instance` only, which the store and
broker pods share (a Deployment's selector cannot change in place, so moving it waits for an opt-in step in a major
release). Everything else that picks app pods names the component, so it never reaches a store pod.

- WS-1: the known overlap, pinned so a change to it is deliberate: the app Deployment's selector is exactly
  `{name, instance}`, and it is the only workload selector that matches another workload's pods.
- WS-2: each workload's selector matches its own pods.
- WS-3: the app's Service and PodDisruptionBudget select `app.kubernetes.io/component: main`, so they match the app
  pods and no other workload's.
- WS-4: every NetworkPolicy that selects app pods by the app's labels names `component: main` and matches no other
  workload's pods (the release-wide default deny, which selects by instance only, is exempt).
- WS-5: no doc or script in the repository runs `kubectl exec` or `kubectl logs` on `deploy/<the app Deployment>`,
  which can pick a store pod; they use the Service (`svc/...`) instead.
- WS-6: no doc or script names a chart object in a `kubectl` command as `<release>-pipeshub-ai`: the chart's fullname
  is the release name alone when that contains `pipeshub-ai`, and `fullnameOverride` replaces it, so the command
  would fail with NotFound. They write `<release fullname>`.
- WS-7: a doc that spells out how the release fullname is made states the whole `pipeshub-ai.fullname` rule:
  `fullnameOverride`, `nameOverride` and the cut to 63 characters. A partial rule sends `nameOverride` users to a
  name that does not exist.
"""

import re
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any

import yaml

from test_node_logging import APP, CHART
from test_operator_settings import BASE, VARIANTS

EXTRA = {
    "local": ["-f", "values-local.yaml"],
    "local-netpol": ["-f", "values-local.yaml", "--set", "networkPolicy.enabled=true"],
    "local-parsing": ["-f", "values-local.yaml", "--set", "parsing.enabled=true", "--set", "hardened=true"],
    "local-etcd-broker": ["-f", "values-local.yaml", "--set", "etcd.enabled=true", "--set", "config.kvStoreType=etcd",
                          "--set", "config.sandboxMode=broker", "--set", "sandbox.dind.enabled=true",
                          "--set", "networkPolicy.enabled=true"],
}
WORKLOADS = ("Deployment", "StatefulSet")
APP_SELECTOR = {"app.kubernetes.io/name": "pipeshub-ai", "app.kubernetes.io/instance": "ci"}
MAIN = {**APP_SELECTOR, "app.kubernetes.io/component": "main"}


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


def match_labels(selector: dict[str, Any] | None) -> dict[str, str]:
    return (selector or {}).get("matchLabels") or {}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class WorkloadSelectors(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rendered = {name: render(*args) for name, args in {**VARIANTS, **EXTRA}.items()}

    def app(self, docs: list[dict[str, Any]]) -> dict[str, Any]:
        return next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == APP)

    def others(self, docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [w for w in workloads(docs) if w["metadata"]["name"] != APP]

    def test_ws1_the_app_deployment_overlap_is_the_known_one(self) -> None:
        for name, docs in self.rendered.items():
            app = self.app(docs)
            self.assertEqual(app["spec"]["selector"]["matchLabels"], APP_SELECTOR, name)
            self.assertTrue(any(selects(APP_SELECTOR, pod_labels(w)) for w in self.others(docs)),
                            f"{name}: the overlap is gone; update the README note and this test")
            for a in self.others(docs):
                selector = match_labels(a["spec"]["selector"])
                for b in workloads(docs):
                    if a is b:
                        continue
                    self.assertFalse(
                        selects(selector, pod_labels(b)),
                        f"{name}: {a['kind']}/{a['metadata']['name']} selector {selector} also selects "
                        f"{b['kind']}/{b['metadata']['name']} pods {pod_labels(b)}",
                    )

    def test_ws2_each_selector_selects_its_own_pods(self) -> None:
        for name, docs in self.rendered.items():
            for w in workloads(docs):
                self.assertTrue(selects(match_labels(w["spec"]["selector"]), pod_labels(w)),
                                f"{name}: {w['metadata']['name']} selector does not select its own pods")
            self.assertEqual(pod_labels(self.app(docs)).get("app.kubernetes.io/component"), "main", name)

    def test_ws3_service_and_budget_select_the_app_component(self) -> None:
        for name, docs in self.rendered.items():
            svc = next(d for d in docs if d["kind"] == "Service" and d["metadata"]["name"] == APP)
            self.assertEqual(svc["spec"]["selector"], MAIN, name)
            selectors = [svc["spec"]["selector"]]
            selectors += [match_labels(d["spec"]["selector"]) for d in docs
                          if d["kind"] == "PodDisruptionBudget" and d["metadata"]["name"] == APP]
            for selector in selectors:
                self.assertEqual(selector.get("app.kubernetes.io/component"), "main", name)
                self.assertTrue(selects(selector, pod_labels(self.app(docs))), name)
                hit = [w["metadata"]["name"] for w in self.others(docs) if selects(selector, pod_labels(w))]
                self.assertEqual(hit, [], f"{name}: {selector} selects {hit}")

    def test_ws3b_a_budget_is_rendered_somewhere(self) -> None:
        self.assertTrue(any(d["kind"] == "PodDisruptionBudget" and d["metadata"]["name"] == APP
                            for docs in self.rendered.values() for d in docs))

    def test_ws4_network_policies_name_the_app_component(self) -> None:
        checked = 0
        for name, docs in self.rendered.items():
            app_pods = pod_labels(self.app(docs))
            for d in docs:
                if d["kind"] != "NetworkPolicy":
                    continue
                selector = match_labels(d["spec"].get("podSelector"))
                if "app.kubernetes.io/name" not in selector or not selects(selector, app_pods):
                    continue
                checked += 1
                self.assertEqual(selector.get("app.kubernetes.io/component"), "main", f"{name}: {d['metadata']['name']}")
                hit = [w["metadata"]["name"] for w in self.others(docs) if selects(selector, pod_labels(w))]
                self.assertEqual(hit, [], f"{name}: NetworkPolicy/{d['metadata']['name']} selects {hit}")
        self.assertGreater(checked, 0, "no NetworkPolicy selects the app pods in any variant")


REPO = Path(__file__).resolve().parents[3]
APP_DEPLOY_EXEC = re.compile(
    r"kubectl\b[^\n]*\b(?:exec|logs|attach|cp)\b[^\n]*[\s\"'`]deploy(?:ment)?/[\"']?"
    r"(?:<release>-pipeshub-ai|<release(?: fullname)?>|pipeshub-ai|\$(?:\{RELEASE\}|RELEASE)|\{self\.env\[.E2E_APP_DEPLOYMENT.\]\})"
    r"(?![\w-])"
)
SCANNED = ("docs", "deployment", "integration-tests", "scripts")
SUFFIXES = {".md", ".mdx", ".sh", ".py", ".txt", ".yaml", ".yml", ".tpl"}


FIXED_SUFFIX_NAME = re.compile(r"kubectl\b[^\n]*\b[a-z]+/[\"']?(?:<release>|\$\{?RELEASE\}?)-pipeshub-ai(?![\w])")


def scanned_lines():
    for top in SCANNED:
        for path in (REPO / top).rglob("*"):
            if path.suffix not in SUFFIXES or not path.is_file() or "node_modules" in path.parts:
                continue
            if path.resolve() == Path(__file__).resolve():
                continue
            for n, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
                yield f"{path.relative_to(REPO)}:{n}", line


class AppDeploymentExec(unittest.TestCase):
    def test_ws5_no_exec_or_logs_on_the_app_deployment(self) -> None:
        hits = [
            f"{where}: {line.strip()}"
            for where, line in scanned_lines()
            if APP_DEPLOY_EXEC.search(line) and "Do not run" not in line
        ]
        self.assertEqual(hits, [], "use svc/<release fullname> instead:\n" + "\n".join(hits))

    def test_ws6_kubectl_names_the_release_fullname(self) -> None:
        hits = [f"{where}: {line.strip()}" for where, line in scanned_lines() if FIXED_SUFFIX_NAME.search(line)]
        self.assertEqual(hits, [], "write <release fullname>, not <release>-pipeshub-ai:\n" + "\n".join(hits))


    def test_ws7_a_spelled_out_fullname_rule_is_the_whole_rule(self) -> None:
        explained = {}
        for where, line in scanned_lines():
            path = where.rsplit(":", 1)[0]
            if path.endswith((".md", ".mdx")):
                explained.setdefault(path, []).append(line)
        hits = []
        for path, lines in explained.items():
            text = "\n".join(lines)
            if "fullnameOverride" in text and re.search(r"release name when it contains", text):
                missing = [term for term in ("nameOverride", "63") if not re.search(rf"(?<!full){term}", text)]
                if missing:
                    hits.append(f"{path}: missing {missing}")
        self.assertEqual(hits, [], "state the whole pipeshub-ai.fullname rule:\n" + "\n".join(hits))


if __name__ == "__main__":
    unittest.main()
