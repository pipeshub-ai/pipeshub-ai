"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_cloud_presets.py'  (needs helm and PyYAML)

The GKE and AKS presets, the Gateway manifests they attach to, and the commands their guides give.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import netpol_check
import yaml

CHART = Path(__file__).resolve().parent.parent / "pipeshub-ai"
HELM = CHART.parent
REPO = HELM.parent.parent
CLOUDS = ("gke", "aks")
# The settings an operator always gives, as the guides do.
OPERATOR = [
    "--set", "secretManagement.existingSecrets.enabled=true",
    "--set", "secretManagement.existingSecrets.appSecretName=pipeshub-ai-secrets",
    "--set", "config.frontendPublicUrl=https://pipeshub.example.com",
    "--set", "config.allowedOrigins=https://pipeshub.example.com",
    "--set", "httpRoute.hostnames={pipeshub.example.com}",
]
HARDENED = ["--set", "hardened=true"]


def helm(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", "template", "pipeshub-ai", str(CHART), "-n", "pipeshub", *args],
                          capture_output=True, text=True, timeout=120, check=False)


def docs(*args: str) -> list[dict[str, Any]]:
    out = helm(*args)
    if out.returncode:
        raise AssertionError(out.stderr)
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def preset(cloud: str, *args: str) -> list[dict[str, Any]]:
    return docs("-f", str(CHART / f"values-{cloud}.yaml"), *OPERATOR, *args)


def of(rendered: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [d for d in rendered if d["kind"] == kind]


def one(rendered: list[dict[str, Any]], kind: str, name: str = "pipeshub-ai") -> dict[str, Any]:
    (found,) = [d for d in of(rendered, kind) if d["metadata"]["name"] == name]
    return found


def manifests(path: Path) -> list[dict[str, Any]]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def app_env(rendered: list[dict[str, Any]]) -> dict[str, str]:
    spec = one(rendered, "Deployment")["spec"]["template"]["spec"]
    (app,) = [c for c in spec["containers"] if c["name"] == "pipeshub-ai"]
    return {e["name"]: e.get("value") for e in app["env"]}


class ChartBuilt(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not (CHART / "charts").is_dir():
            subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)


class GatewayTemplates(ChartBuilt):
    def test_nothing_gateway_or_gke_renders_by_default(self) -> None:
        kinds = {d["kind"] for d in docs("--set", "sandbox.dind.enabled=true", "--set", "persistence.accessModes={ReadWriteMany}", "--set", "secretKey=k",
                                         "--set", "qdrant.apiKey=q", "--set", "neo4j.auth.password=n",
                                         "--set", "redis.auth.password=r", "--set", "mongodb.auth.rootPassword=m")}
        self.assertFalse(kinds & {"HTTPRoute", "GCPBackendPolicy", "HealthCheckPolicy"}, kinds)

    def test_a_route_without_a_gateway_is_refused(self) -> None:
        out = helm("-f", str(CHART / "values-gke.yaml"), *OPERATOR, "--set", "httpRoute.parentRefs=null")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("httpRoute.parentRefs is required", out.stderr)

    def test_routes_reach_the_apps_service_and_the_connector_only_when_named(self) -> None:
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                rendered = preset(cloud)
                (route,) = of(rendered, "HTTPRoute")
                self.assertEqual(route["spec"]["rules"][0]["backendRefs"], [{"name": "pipeshub-ai", "port": 3001}])
                self.assertEqual(route["spec"]["hostnames"], ["pipeshub.example.com"])
                self.assertEqual(of(rendered, "Ingress"), [])
                both = preset(cloud, "--set", "httpRoute.connectorHostnames={connect.example.com}")
                connector = one(both, "HTTPRoute", "pipeshub-ai-connector")["spec"]
                self.assertEqual(connector["hostnames"], ["connect.example.com"])
                self.assertEqual(connector["rules"][0]["backendRefs"][0]["port"], 8088)


class Presets(ChartBuilt):
    def test_gke_does_not_cut_a_streamed_answer_and_drains(self) -> None:
        policy = one(preset("gke"), "GCPBackendPolicy")["spec"]
        self.assertEqual(policy["targetRef"], {"group": "", "kind": "Service", "name": "pipeshub-ai"})
        # The load balancer's default is 30 s for the whole response; 86400 is the most it honours.
        self.assertEqual(policy["default"]["timeoutSec"], 86400)
        self.assertEqual(policy["default"]["connectionDraining"]["drainingTimeoutSec"], 300)

    def test_gke_health_check_follows_the_readiness_probe(self) -> None:
        for caps, path in (("none", "/api/v1/health"), ("ready-probes", "/api/v1/health/ready")):
            with self.subTest(caps=caps):
                check = one(preset("gke", "--set", f"image.capabilities={caps}"), "HealthCheckPolicy")["spec"]
                self.assertEqual(check["default"]["config"]["httpHealthCheck"],
                                 {"portSpecification": "USE_FIXED_PORT", "port": 3001, "requestPath": path})

    def test_aks_route_has_no_request_timeout(self) -> None:
        for route in of(preset("aks", "--set", "httpRoute.connectorHostnames={c.example.com}"), "HTTPRoute"):
            self.assertEqual(route["spec"]["rules"][0]["timeouts"], {"request": "0s"})
        self.assertEqual(of(preset("aks"), "GCPBackendPolicy"), [])

    def test_the_app_counts_the_proxies_in_front_of_it(self) -> None:
        self.assertEqual(app_env(preset("gke"))["TRUST_PROXY"], "2")
        self.assertEqual(app_env(preset("aks"))["TRUST_PROXY"], "1")

    def test_two_fixed_replicas_share_a_read_write_many_volume_on_the_app_nodes(self) -> None:
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                rendered = preset(cloud)
                deployment = one(rendered, "Deployment")["spec"]
                self.assertEqual(deployment["replicas"], 2)
                pod = deployment["template"]["spec"]
                self.assertEqual(pod["nodeSelector"], {"pipeshub/role": "app"})
                keys = [t["podAffinityTerm"]["topologyKey"]
                        for t in pod["affinity"]["podAntiAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"]]
                self.assertEqual(keys, ["topology.kubernetes.io/zone", "kubernetes.io/hostname"])
                claim = one(rendered, "PersistentVolumeClaim")["spec"]
                self.assertEqual(claim["accessModes"], ["ReadWriteMany"])

    def test_every_named_storage_class_is_in_the_file_the_guide_applies_and_keeps_data(self) -> None:
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                classes = {c["metadata"]["name"]: c for c in manifests(HELM / cloud / "storageclasses.yaml")}
                self.assertEqual({c["reclaimPolicy"] for c in classes.values()}, {"Retain"})
                rendered = preset(cloud)
                named = {one(rendered, "PersistentVolumeClaim")["spec"]["storageClassName"]}
                for stateful in of(rendered, "StatefulSet"):
                    named |= {t["spec"].get("storageClassName")
                              for t in stateful["spec"].get("volumeClaimTemplates", [])}
                self.assertEqual(named, set(classes))

    def test_the_routes_attach_to_the_shipped_gateway(self) -> None:
        for cloud, gateway_namespace in (("gke", "pipeshub"), ("aks", "pipeshub-gateway")):
            with self.subTest(cloud=cloud):
                (gateway,) = [d for d in manifests(HELM / cloud / "gateway.yaml") if d["kind"] == "Gateway"]
                listeners = {listener["name"]: listener for listener in gateway["spec"]["listeners"]}
                (ref,) = one(preset(cloud), "HTTPRoute")["spec"]["parentRefs"]
                self.assertEqual(ref["name"], gateway["metadata"]["name"])
                self.assertEqual(ref.get("namespace", "pipeshub"), gateway_namespace)
                self.assertEqual(listeners[ref["sectionName"]]["protocol"], "HTTPS")
                (redirect,) = [d for d in manifests(HELM / cloud / "gateway.yaml") if d["kind"] == "HTTPRoute"]
                self.assertEqual(redirect["spec"]["parentRefs"][0]["sectionName"], "http")

    def test_hardened_network_policy_holds_and_admits_only_the_load_balancer(self) -> None:
        """netpol_check's world has an in-cluster ingress-nginx controller, which neither cloud runs: its two paths
        are the only difference it may report (nothing wider, nothing else blocked)."""
        for cloud in CLOUDS:
            for capabilities in ([], ["--set", "image.capabilities=none"]):
                with self.subTest(cloud=cloud, capabilities=capabilities):
                    problems = netpol_check.check_docs(preset(cloud, *HARDENED, *capabilities))
                    self.assertEqual(
                        [p.split(" -> ")[0] for p in problems],
                        ["expected but blocked: ingress-controller"] * 2, problems)

    def test_the_network_policy_admits_each_clouds_own_front_end(self) -> None:
        def peers(cloud: str) -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []
            for policy in of(preset(cloud, *HARDENED), "NetworkPolicy"):
                if policy["spec"]["podSelector"].get("matchLabels", {}).get("app.kubernetes.io/component") != "main":
                    continue
                for rule in policy["spec"].get("ingress") or []:
                    if any(p.get("port") == 3001 for p in rule.get("ports", [])):
                        found += rule.get("from", [])
            return found

        gke = peers("gke")
        for cidr in ("35.191.0.0/16", "130.211.0.0/22"):
            self.assertIn({"ipBlock": {"cidr": cidr}}, gke)
        self.assertIn({"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "pipeshub-gateway"}}},
                      peers("aks"))


class Guides(ChartBuilt):
    """What docs/deployment/{gke,aks}.md tell the reader to run, run as written where no cloud is needed."""

    def guide(self, cloud: str) -> str:
        return (REPO / "docs" / "deployment" / f"{cloud}.md").read_text(encoding="utf-8")

    def blocks(self, cloud: str, language: str) -> list[str]:
        return re.findall(rf"^```{language}\n(.*?)^```$", self.guide(cloud), re.M | re.S)

    def settings(self, cloud: str) -> str:
        (block,) = [b for b in self.blocks(cloud, "bash") if f"cat > pipeshub-{cloud}.yaml <<YAML" in b]
        return block.split("<<YAML\n", 1)[1].split("\nYAML\n", 1)[0].replace("${PIPESHUB_HOST}", "pipeshub.example.com")

    def test_bash_blocks_parse(self) -> None:
        for cloud in CLOUDS:
            for block in self.blocks(cloud, "bash"):
                out = subprocess.run(["bash", "-n"], input=block, capture_output=True, text=True, check=False)
                self.assertEqual(out.returncode, 0, out.stderr + block)

    def test_named_repository_files_exist(self) -> None:
        for cloud in CLOUDS:
            named = set(re.findall(r"deployment/helm/[\w./-]+\.yaml", self.guide(cloud)))
            self.assertIn(f"deployment/helm/pipeshub-ai/values-{cloud}.yaml", named)
            for path in named:
                self.assertTrue((REPO / path).is_file(), path)

    def test_the_documented_install_and_upgrade_render(self) -> None:
        for cloud in CLOUDS:
            commands = re.findall(r"^helm upgrade .*?--timeout 30m$", self.guide(cloud), re.M | re.S)
            self.assertEqual(len(commands), 3, "private install, publish, upgrade")
            connector = self.blocks(cloud, "yaml")[0]
            for number, command in enumerate(commands):
                for extra in ("", connector):
                    with self.subTest(cloud=cloud, connector=bool(extra)), tempfile.TemporaryDirectory() as tmp:
                        values = yaml.safe_load(self.settings(cloud))
                        values.update(yaml.safe_load(extra) or {})
                        Path(tmp, f"pipeshub-{cloud}.yaml").write_text(yaml.safe_dump(values), encoding="utf-8")
                        shutil.copytree(HELM, Path(tmp, "deployment", "helm"), symlinks=True)
                        # `helm template` takes the same release, chart, namespace and values; it needs no cluster.
                        words = command.replace("\\\n", " ").replace('"$NAMESPACE"', "pipeshub").split()
                        words = [w for w in words if w not in ("upgrade", "--install", "--wait", "--timeout", "30m")]
                        out = subprocess.run(["helm", "template", *words[1:]], cwd=tmp, capture_output=True,
                                             text=True, timeout=120, check=False)
                        self.assertEqual(out.returncode, 0, out.stderr)
                        rendered = [d for d in yaml.safe_load_all(out.stdout) if d]
                        self.assertEqual(one(rendered, "Deployment")["spec"]["replicas"], 2)
                        routes = 0 if number == 0 else 2 if extra else 1
                        self.assertEqual(len(of(rendered, "HTTPRoute")), routes)

    def test_nothing_is_public_before_the_first_admin_exists(self) -> None:
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                code = "".join(self.blocks(cloud, "bash"))
                install = code.index("helm upgrade --install")
                admin = code.index("kubectl port-forward")
                gateway = code.index(f"-f deployment/helm/{cloud}/gateway.yaml")
                self.assertIn("--set httpRoute.enabled=false", code[install:admin])
                self.assertLess(admin, gateway, "the Gateway is created only after the first sign-up")

    def test_a_guide_pinned_to_1_3_0_never_sets_hardened(self) -> None:
        """The 1.3.0 image's start script writes under /app and exits when the root file system is read-only."""
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                values = yaml.safe_load(self.settings(cloud))
                self.assertTrue(values["image"]["tag"].startswith("1.3.0"), "revisit this test with the pin")
                self.assertNotIn("hardened", values)
                code = "".join(self.blocks(cloud, "bash") + self.blocks(cloud, "yaml"))
                self.assertNotRegex(code, r"hardened *[:=] *true")
                self.assertFalse(yaml.safe_load((CHART / f"values-{cloud}.yaml").read_text(encoding="utf-8")).get("hardened"))
                self.assertIn("**no NetworkPolicies**", self.guide(cloud))

    def test_a_guide_pinned_to_1_3_0_never_recommends_local_storage(self) -> None:
        """1.3.0 writes Local uploads under $HOME, which the chart mounts as an emptyDir: they die with the pod."""
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                self.assertTrue(yaml.safe_load(self.settings(cloud))["image"]["tag"].startswith("1.3.0"),
                                "revisit this test with the pin")
                text = self.guide(cloud).replace("externalTrafficPolicy: Local", "")
                for paragraph in text.split("\n\n"):
                    if re.search(r"\bLocal\b", paragraph):
                        self.assertIn("never Local", paragraph)
                first_admin = text[text.index("Create the first admin"):text.index("Publish it")]
                for words in ("Amazon S3, never Local", "a release after 1.3.0"):
                    self.assertIn(words, first_admin)
                # The 1.3.0 setup page hides Azure Blob (step-storage.tsx), so a guide cannot send a reader there.
                self.assertNotRegex(text, r"S3 or (an )?Azure Blob")

    def test_each_guide_says_it_has_not_run_on_a_live_cluster(self) -> None:
        for cloud in CLOUDS:
            self.assertIn("has not been tested on a live cluster", self.guide(cloud))


if __name__ == "__main__":
    unittest.main()
