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
- WS-5: no doc or script in the repository runs `kubectl exec` or `kubectl logs` on `deploy/<the app Deployment>`
  (any spelling of the resource, and a command continued over lines counts as one), which can pick a store pod; they
  use the Service (`svc/...`) instead.
- WS-6: no doc or script names a chart object in a `kubectl` command as `<release>-pipeshub-ai`: the chart's fullname
  is the release name alone when that contains `pipeshub-ai`, and `fullnameOverride` replaces it, so the command
  would fail with NotFound. They write `<release fullname>`.
- WS-7: a doc paragraph that spells out how the release fullname is made states the whole `pipeshub-ai.fullname`
  rule: `fullnameOverride`, `nameOverride`, the cut to 63 characters and the trailing `-` dropped after it. A partial
  rule sends some users to a name that does not exist.
- WS-8: the app Deployment carries `app.kubernetes.io/component: main` itself, so the documented lookup
  `kubectl get deployment -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=main` names it, and
  only it.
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

    def test_ws8_the_documented_lookup_names_the_app_deployment_only(self) -> None:
        lookup = {"app.kubernetes.io/instance": "ci", "app.kubernetes.io/component": "main"}
        for name, docs in self.rendered.items():
            found = [d["metadata"]["name"] for d in docs
                     if d["kind"] == "Deployment" and selects(lookup, d["metadata"].get("labels", {}))]
            self.assertEqual(found, [APP], name)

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
    r"kubectl\b[^\n]*\b(?:exec|logs|attach|cp)\b[^\n]*[\s\"'`]deploy(?:ments?)?/[\"']?"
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


def join_continued(lines):
    """(where, line) pairs, with a line continued by a trailing backslash joined to the next of its file: one shell
    command each, reported at its first line."""
    held: tuple[str, str] | None = None
    for where, line in lines:
        if held is not None and held[0].rsplit(":", 1)[0] == where.rsplit(":", 1)[0]:
            where, line = held[0], held[1] + " " + line.strip()
        elif held is not None:
            yield held
        held = None
        if line.rstrip().endswith("\\"):
            held = (where, line.rstrip()[:-1])
            continue
        yield where, line
    if held is not None:
        yield held


def fullname_paragraphs():
    """Each paragraph (lines between blank ones) of a scanned Markdown file that explains the release fullname."""
    paragraphs: dict[str, list[list[str]]] = {}
    for where, line in scanned_lines():
        path = where.rsplit(":", 1)[0]
        # Vendored charts explain their own fullname, not this chart's.
        if not path.endswith((".md", ".mdx")) or "/vendor/" in path:
            continue
        blocks = paragraphs.setdefault(path, [[]])
        if line.strip() in ("", "#", "```", "```bash", "```sh"):
            blocks.append([])
        else:
            blocks[-1].append(line)
    for path, blocks in paragraphs.items():
        for block in blocks:
            text = "\n".join(block)
            if re.search(r"\bfullnameOverride\b", text) and re.search(r"\brelease name\b", text):
                yield path, text


class AppDeploymentExec(unittest.TestCase):
    def test_ws5_no_exec_or_logs_on_the_app_deployment(self) -> None:
        hits = [
            f"{where}: {line.strip()}"
            for where, line in join_continued(scanned_lines())
            if APP_DEPLOY_EXEC.search(line) and "Do not run" not in line
        ]
        self.assertEqual(hits, [], "use svc/<release fullname> instead:\n" + "\n".join(hits))

    def test_ws5_counts_a_continued_command_and_the_plural_resource(self) -> None:
        continued = list(join_continued([("a.md:1", "kubectl logs \\"), ("a.md:2", "  deploy/pipeshub-ai"), ("a.md:3", "x")]))
        self.assertEqual(continued, [("a.md:1", "kubectl logs  deploy/pipeshub-ai"), ("a.md:3", "x")])
        for command in (continued[0][1], "kubectl exec deployments/pipeshub-ai -- env"):
            self.assertTrue(APP_DEPLOY_EXEC.search(command), command)
        self.assertFalse(APP_DEPLOY_EXEC.search("kubectl logs svc/pipeshub-ai"))

    def test_ws6_kubectl_names_the_release_fullname(self) -> None:
        hits = [f"{where}: {line.strip()}" for where, line in scanned_lines() if FIXED_SUFFIX_NAME.search(line)]
        self.assertEqual(hits, [], "write <release fullname>, not <release>-pipeshub-ai:\n" + "\n".join(hits))

    def test_ws7_a_spelled_out_fullname_rule_is_the_whole_rule(self) -> None:
        terms = {"nameOverride": r"(?<![A-Za-z])nameOverride\b", "63": r"\b63\b", "trailing -": r"trailing [`\"]?-"}
        hits, seen = [], 0
        for path, text in fullname_paragraphs():
            seen += 1
            missing = [name for name, pattern in terms.items() if not re.search(pattern, text)]
            if missing:
                hits.append(f"{path}: missing {missing}")
        self.assertGreater(seen, 0, "no doc explains the release fullname: the check has nothing to read")
        self.assertEqual(hits, [], "state the whole pipeshub-ai.fullname rule:\n" + "\n".join(hits))


if __name__ == "__main__":
    unittest.main()
