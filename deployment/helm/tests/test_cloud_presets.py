"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_cloud_presets.py'  (needs helm and PyYAML)

The GKE and AKS presets, the Gateway manifests they attach to, and the commands their guides give.
"""

from __future__ import annotations

import json
import os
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
# The step that publishes: the presets install without a route.
PUBLISH = ["--set", "httpRoute.enabled=true"]
HARDENED = ["--set", "hardened=true"]
# The top-level value keys a chart release can already hold in its stored values. A key that is not listed is new,
# and `helm upgrade --reuse-values` renders the templates without it.
EARLIER_VALUES_KEYS = frozenset("""
addressRateLimitPerMinute affinity agentHarness allowRename arango celery codeGraph config dataExplorer
dockerProxyBrokerToken dockerProxyToken etcd extraEnv extraEnvFrom extraSecretData extraVolumeMounts extraVolumes
fullnameOverride global hardened healthCheck image imagePullSecrets ingress kafka kbDirectDownload khRead logging
maxAuthRequestsPerMinute messageBroker metrics mongodb nameOverride neo4j networkPolicy nodeSelector parsing
persistence podAnnotations podDisruptionBudget podLabels podSecurityContext postgresExporter preStopSleepSeconds
preset qdrant redis replicaCount replicaRange resources rollingUpdate s3SignatureV4Preload sandbox sandboxBroker
sandboxBrokerComponentKey sandboxBrokerComponentKeyPrevious secretKey secretKeyAsFile secretKeyNext
secretKeyPrevious secretManagement securityContext service serviceAccount spreadAcrossNodes storeSecurity storeTls
telemetry terminationGracePeriodSeconds tolerations trustProxy updateCheck vectorDb volumeMounts volumes zookeeper
""".split())


def helm(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", "template", "pipeshub-ai", str(CHART), "-n", "pipeshub", *args],
                          capture_output=True, text=True, timeout=120, check=False)


def docs(*args: str) -> list[dict[str, Any]]:
    out = helm(*args)
    if out.returncode:
        raise AssertionError(out.stderr)
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def preset(cloud: str, *args: str) -> list[dict[str, Any]]:
    return docs("-f", str(CHART / f"values-{cloud}.yaml"), *OPERATOR, *PUBLISH, *args)


def app_ingress(rendered: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Who the network policy lets reach the app on its public port."""
    found: list[dict[str, Any]] = []
    for policy in of(rendered, "NetworkPolicy"):
        if policy["spec"]["podSelector"].get("matchLabels", {}).get("app.kubernetes.io/component") == "main":
            for rule in policy["spec"].get("ingress") or []:
                # A rule without ports covers every port, and one without `from` admits every source.
                if not rule.get("ports") or any(p.get("port", 3001) == 3001 for p in rule["ports"]):
                    found += rule.get("from") or [{"any": "source"}]
    return found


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
        out = helm("-f", str(CHART / "values-gke.yaml"), *OPERATOR, *PUBLISH, "--set", "httpRoute.parentRefs=null")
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


    def test_values_stored_by_an_earlier_release_still_render(self) -> None:
        new = sorted(set(yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))) - EARLIER_VALUES_KEYS)
        self.assertIn("httpRoute", new)
        base = ["-f", str(CHART / "values-eks.yaml"), "--set", "secretKey=k", "--set", "qdrant.apiKey=q",
                "--set", "neo4j.auth.password=n", "--set", "redis.auth.password=r",
                "--set", "mongodb.auth.rootPassword=m"]
        for removed in [[key] for key in new] + [new]:
            with self.subTest(removed=removed):
                out = helm(*base, *[a for key in removed for a in ("--set", f"{key}=null")])
                self.assertEqual(out.returncode, 0, out.stderr)

    def test_a_route_never_attaches_to_the_plain_http_listener(self) -> None:
        for refs in ('[{"name":"pipeshub-gateway"}]', '[{"name":"g","sectionName":"https"},{"name":"g2"}]',
                     '[{"name":"g","port":80}]', '[{"name":"g","sectionName":"http"}]'):
            with self.subTest(refs=refs):
                out = helm("-f", str(CHART / "values-gke.yaml"), *OPERATOR, *PUBLISH, "--set-json", f"httpRoute.parentRefs={refs}")
                self.assertNotEqual(out.returncode, 0)
                self.assertIn("sectionName", out.stderr)
        preset("gke", "--set-json", 'httpRoute.parentRefs=[{"name":"g","port":443}]')

    def test_two_routes_never_get_the_same_name(self) -> None:
        # 63 characters ending in "-connector": cutting it to make room for the suffix gives the same name back.
        name = "a" * 53 + "-connector"
        out = helm("-f", str(CHART / "values-gke.yaml"), *OPERATOR, *PUBLISH, "--set", f"fullnameOverride={name}",
                   "--set", "httpRoute.enabled=true", "--set-json", 'httpRoute.connectorHostnames=["c.example.com"]')
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("fullnameOverride", out.stderr)

    def test_the_gke_backup_plan_survives_the_filestore_volume(self) -> None:
        # Backup for GKE fails a backup that meets a Filestore volume, unless the plan is permissive.
        guide = (CHART.parents[2] / "docs" / "deployment" / "gke.md").read_text()
        (plan,) = re.findall(r"backup-plans create .*?[^\\\\]\n", guide, re.S)
        self.assertIn("--permissive-mode", plan)

    def test_a_name_given_without_braces_is_refused(self) -> None:
        for key in ("hostnames", "connectorHostnames", "parentRefs"):
            with self.subTest(key=key):
                out = helm("-f", str(CHART / "values-gke.yaml"), *OPERATOR, *PUBLISH, "--set", f"httpRoute.{key}=one")
                self.assertNotEqual(out.returncode, 0)
                self.assertIn(f"'httpRoute.{key}={{value}}'", out.stderr)

    def test_changing_one_health_check_field_keeps_the_others(self) -> None:
        def config(*args: str) -> dict[str, Any]:
            return one(preset("gke", "--set", "image.capabilities=none", *args), "HealthCheckPolicy")["spec"]["default"]["config"]

        prefix = "gke.healthCheckPolicy.config."
        self.assertEqual(config("--set", prefix + "httpHealthCheck.requestPath=/x"),
                         {"type": "HTTP", "httpHealthCheck": {"portSpecification": "USE_FIXED_PORT", "port": 3001,
                                                              "requestPath": "/x"}})
        self.assertNotIn("port", config("--set", prefix + "httpHealthCheck.portSpecification=USE_SERVING_PORT")
                         ["httpHealthCheck"])
        self.assertNotIn("httpHealthCheck", config("--set", prefix + "type=TCP"))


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
        gke = app_ingress(preset("gke", *HARDENED))
        for cidr in ("35.191.0.0/16", "130.211.0.0/22"):
            self.assertIn({"ipBlock": {"cidr": cidr}}, gke)
        self.assertIn({"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "pipeshub-gateway"}}},
                      app_ingress(preset("aks", *HARDENED)))

    def test_until_the_route_is_on_a_preset_opens_nothing(self) -> None:
        """The first sign-up becomes the administrator: no route, no trusted proxy and no way in for the Gateway."""
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                private = docs("-f", str(CHART / f"values-{cloud}.yaml"), *OPERATOR, *HARDENED)
                self.assertEqual(of(private, "HTTPRoute") + of(private, "Ingress"), [])
                self.assertNotIn("TRUST_PROXY", app_env(private))
                self.assertTrue(of(private, "NetworkPolicy"))
                own = one(private, "NetworkPolicy")["spec"]["podSelector"]["matchLabels"]
                self.assertEqual(app_ingress(private), [{"podSelector": {"matchLabels": own}}],
                                 "only the app's own replicas")
                for rule in ("{}", '{"ports":[{"port":3001}]}'):
                    opened = docs("-f", str(CHART / f"values-{cloud}.yaml"), *OPERATOR, *HARDENED,
                                  "--set-json", f"networkPolicy.ingress=[{rule}]")
                    self.assertIn({"any": "source"}, app_ingress(opened))

    def test_the_operators_own_proxy_count_wins(self) -> None:
        self.assertEqual(app_env(preset("gke", "--set-string", "trustProxy=3"))["TRUST_PROXY"], "3")
        for none in ("0", "false"):  # numbers and booleans, as a values file gives them: trust no proxy
            with self.subTest(none=none):
                self.assertNotIn("TRUST_PROXY", app_env(preset("gke", "--set", f"trustProxy={none}")))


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

    def render_documented(self, cloud: str, changes: dict[str, Any]) -> list[dict[str, Any]]:
        """The guide's one helm command, with its settings file changed as the guide says, as `helm template`."""
        (command,) = re.findall(r"^helm upgrade .*?--timeout 30m$", self.guide(cloud), re.M | re.S)
        with tempfile.TemporaryDirectory() as tmp:
            values = yaml.safe_load(self.settings(cloud))
            for key, value in changes.items():
                values[key] = {**values.get(key, {}), **value}
            Path(tmp, f"pipeshub-{cloud}.yaml").write_text(yaml.safe_dump(values), encoding="utf-8")
            shutil.copytree(HELM, Path(tmp, "deployment", "helm"), symlinks=True)
            # `helm template` takes the same release, chart, namespace and values; it needs no cluster.
            words = command.replace("\\\n", " ").replace('"${NAMESPACE:?set it as in step 1}"', "pipeshub").split()
            words = [w for w in words if w not in ("upgrade", "--install", "--wait", "--timeout", "30m")]
            out = subprocess.run(["helm", "template", *words[1:]], cwd=tmp, capture_output=True, text=True,
                                 timeout=120, check=False)
            self.assertEqual(out.returncode, 0, out.stderr)
            return [d for d in yaml.safe_load_all(out.stdout) if d]

    def test_the_documented_command_installs_privately_then_publishes(self) -> None:
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                private = self.render_documented(cloud, {})
                self.assertEqual(of(private, "HTTPRoute") + of(private, "Ingress"), [])
                self.assertEqual({s["spec"].get("type", "ClusterIP") for s in of(private, "Service")}, {"ClusterIP"})
                published = self.render_documented(cloud, {"httpRoute": {"enabled": True}})
                self.assertEqual(len(of(published, "HTTPRoute")), 1)
                connector = self.render_documented(cloud, yaml.safe_load(self.blocks(cloud, "yaml")[0]))
                self.assertEqual(len(of(connector, "HTTPRoute")), 2)

    def test_nothing_is_public_before_the_first_admin_exists(self) -> None:
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                self.assertFalse(yaml.safe_load(self.settings(cloud))["httpRoute"]["enabled"])
                code = "".join(self.blocks(cloud, "bash"))
                self.assertLess(code.index("kubectl port-forward"), code.index(f"-f deployment/helm/{cloud}/gateway.yaml"),
                                "the Gateway is created only after the first sign-up")

    def test_running_the_steps_again_changes_nothing(self) -> None:
        for cloud in CLOUDS:
            (write,) = [b for b in self.blocks(cloud, "bash") if f"cat > pipeshub-{cloud}.yaml" in b]
            (install,) = [b for b in self.blocks(cloud, "bash") if "helm upgrade --install" in b]
            self.assertNotIn("helm", write)
            stub = 'helm() { echo "$*" >> calls; }\n'
            for shell in [s for s in ("bash", "zsh") if shutil.which(s)]:
                with self.subTest(cloud=cloud, shell=shell), tempfile.TemporaryDirectory() as tmp:
                    def run(script: str, **env: str) -> int:
                        return subprocess.run([shell, "-c", script], cwd=tmp, capture_output=True, check=False,
                                              env={"PATH": os.environ["PATH"], **env}).returncode

                    saved = Path(tmp, f"pipeshub-{cloud}.yaml")
                    self.assertNotEqual(run(write), 0, "no host name")
                    self.assertFalse(saved.exists())
                    self.assertEqual(run(write, PIPESHUB_HOST="p.example.com"), 0)
                    saved.write_text("edited\n", encoding="utf-8")
                    self.assertNotEqual(run(write, PIPESHUB_HOST="p.example.com"), 0)
                    self.assertEqual(saved.read_text(encoding="utf-8"), "edited\n")
                    self.assertNotEqual(run(stub + install), 0, "no namespace")
                    self.assertNotIn("upgrade", Path(tmp, "calls").read_text(encoding="utf-8"))

    def test_commands_carry_no_comments(self) -> None:
        """Interactive zsh, the macOS default, passes a comment to the command as arguments."""
        for cloud in CLOUDS:
            for block in self.blocks(cloud, "bash"):
                heredoc_end = None
                for line in block.splitlines():
                    if heredoc_end:
                        heredoc_end = None if line == heredoc_end else heredoc_end
                        continue
                    opened = re.search(r"<<(\w+)$", line)
                    heredoc_end = opened.group(1) if opened else None
                    self.assertNotRegex(re.sub(r"'[^']*'|\"[^\"]*\"", "", line), r"(^|\s)#", f"{cloud}: {line}")

    def test_a_guide_pinned_to_1_3_0_keeps_network_policies_and_a_writable_app_root(self) -> None:
        """1.3.0 writes /app/process_monitor.log at start; nothing else in the security profile needs a newer image."""
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                self.assertTrue(yaml.safe_load(self.settings(cloud))["image"]["tag"].startswith("1.3.0"),
                                "revisit this test with the pin")
                rendered = self.render_documented(cloud, {})
                self.assertGreater(len(of(rendered, "NetworkPolicy")), 1)
                pod = one(rendered, "Deployment")["spec"]["template"]["spec"]
                (app,) = [c for c in pod["containers"] if c["name"] == "pipeshub-ai"]
                self.assertIs(app["securityContext"]["readOnlyRootFilesystem"], False)

    def test_gke_checks_the_certificate_before_publishing(self) -> None:
        code = "".join(self.blocks("gke", "bash"))
        check = code.index("certificates describe pipeshub --format='value(managed.state)'")
        self.assertLess(check, code.index("-f deployment/helm/gke/gateway.yaml"))
        self.assertIn("`ACTIVE`", self.guide("gke"))

    def test_aks_turns_localdns_off_before_the_install(self) -> None:
        """The network policies cannot allow its node-local address on Cilium."""
        config = json.loads((HELM / "aks" / "localdnsconfig.json").read_text(encoding="utf-8"))
        self.assertEqual(config["mode"], "Disabled")
        code = "".join(self.blocks("aks", "bash"))
        self.assertIn("for POOL in system app data; do", code)
        self.assertLess(code.index("--localdns-config deployment/helm/aks/localdnsconfig.json"),
                        code.index("helm upgrade --install"))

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


def wiring_problems(cloud: str, guide: str, rendered: list[dict[str, Any]], gateway: list[dict[str, Any]],
                    storage: list[dict[str, Any]]) -> list[str]:
    # What must agree between a preset, its manifests and its guide for the site to work and stay private.
    problems: list[str] = []

    def expect(found: Any, wanted: Any, what: str) -> None:
        if found != wanted:
            problems.append(f"{what}: {found!r}, expected {wanted!r}")

    def named(pattern: str) -> str | None:
        found = re.search(pattern, guide)
        return found.group(1) if found else None

    expect({s["spec"].get("type", "ClusterIP") for s in of(rendered, "Service")}, {"ClusterIP"}, "Service types")
    (edge,) = [d for d in gateway if d["kind"] == "Gateway"]
    https = next(li for li in edge["spec"]["listeners"] if li["name"] == "https")
    if cloud == "gke":
        expect((edge["metadata"].get("annotations") or {}).get("networking.gke.io/certmap"),
               named(r"certificate-manager maps create (\S+)"), "certificate map")
        expect([a["value"] for a in edge["spec"]["addresses"]], [named(r"compute addresses create (\S+)")], "address")
        (policy,) = [d for d in gateway if d["kind"] == "GCPGatewayPolicy"]
        expect(policy["spec"]["default"]["sslPolicy"], named(r"compute ssl-policies create (\S+)"), "SSL policy")
        expect(https["allowedRoutes"]["namespaces"]["from"], "Same", "routes admitted")
    else:
        (options,) = [d for d in gateway if d["kind"] == "ConfigMap"]
        expect(edge["spec"]["infrastructure"]["parametersRef"]["name"], options["metadata"]["name"], "options name")
        service = yaml.safe_load(options["data"]["service"])
        expect(service["spec"].get("externalTrafficPolicy"), "Local", "client address")
        expect(https["allowedRoutes"]["namespaces"]["selector"]["matchLabels"],
               {"kubernetes.io/metadata.name": named(r"export NAMESPACE=(\S+)")}, "routes admitted")
        pod = one(rendered, "Deployment")["spec"]["template"]["spec"]
        (app,) = [c for c in pod["containers"] if c["name"] == "pipeshub-ai"]
        (share,) = [d for d in storage if d["provisioner"] == "file.csi.azure.com"]
        user = app["securityContext"]["runAsUser"]
        for option in (f"uid={user}", f"gid={user}"):
            expect(option in share["mountOptions"], True, f"share mounted with {option}")
    return problems


def listener(docs_: list[dict[str, Any]], name: str) -> dict[str, Any]:
    (edge,) = [d for d in docs_ if d["kind"] == "Gateway"]
    return next(li for li in edge["spec"]["listeners"] if li["name"] == name)


def edit_options(gateway: list[dict[str, Any]]) -> None:
    (options,) = [d for d in gateway if d["kind"] == "ConfigMap"]
    options["data"]["service"] = options["data"]["service"].replace("Policy: Local", "Policy: Cluster")


def mount_as_root(storage: list[dict[str, Any]]) -> None:
    (share,) = [d for d in storage if d["provisioner"] == "file.csi.azure.com"]
    share["mountOptions"] = [o.replace("uid=1000", "uid=0") for o in share["mountOptions"]]


# (what breaks, cloud, extra helm arguments, edit of the Gateway file, edit of the storage file)
BREAKS = (
    ("public app Service", "gke", ["--set", "service.type=LoadBalancer"], None, None),
    ("no certificate map", "gke", [], lambda g: g[0]["metadata"].pop("annotations"), None),
    ("wrong SSL policy", "gke", [],
     lambda g: g[-1]["spec"]["default"].update(sslPolicy="other"), None),
    ("client address lost", "aks", [], edit_options, None),
    ("wrong namespace admitted", "aks", [],
     lambda g: listener(g, "https")["allowedRoutes"]["namespaces"]["selector"]["matchLabels"].update(
         {"kubernetes.io/metadata.name": "default"}), None),
    ("share mounted as root", "aks", [], None, mount_as_root),
)


class Wiring(ChartBuilt):
    def problems(self, cloud: str, extra: list[str], edit_gateway: Any, edit_storage: Any) -> list[str]:
        gateway = manifests(HELM / cloud / "gateway.yaml")
        storage = manifests(HELM / cloud / "storageclasses.yaml")
        if edit_gateway:
            edit_gateway(gateway)
        if edit_storage:
            edit_storage(storage)
        guide = (REPO / "docs" / "deployment" / f"{cloud}.md").read_text(encoding="utf-8")
        return wiring_problems(cloud, guide, preset(cloud, *extra), gateway, storage)

    def test_manifests_preset_and_guide_agree(self) -> None:
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                self.assertEqual(self.problems(cloud, [], None, None), [])

    def test_each_known_break_is_reported(self) -> None:
        for what, cloud, extra, edit_gateway, edit_storage in BREAKS:
            with self.subTest(what):
                self.assertEqual(len(set(p.split(":")[0].split(" with ")[0] for p in
                                         self.problems(cloud, extra, edit_gateway, edit_storage))), 1)


if __name__ == "__main__":
    unittest.main()
