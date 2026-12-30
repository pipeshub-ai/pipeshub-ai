"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_eks_upgrade_commands.py'  (needs helm and PyYAML)

The `helm upgrade` commands of the EKS guide, run by real Helm against a release that a small local stand-in for the
Kubernetes API holds. They must change what they name and nothing else: a values file passed again replaces what the
release was installed with, and for an install from `--existing-cluster` that made an internal load balancer public.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yaml

REPO = Path(__file__).resolve().parents[3]
CHART = REPO / "deployment" / "helm" / "pipeshub-ai"
GUIDE = (REPO / "docs" / "deployment" / "aws-eks.md").read_text(encoding="utf-8")
PRESET, SINGLE_AZ = "values-eks.yaml", "values-eks-single-az.yaml"
ALB = "alb.ingress.kubernetes.io/"
HOST = "pipeshub.internal.example.com"
NAMESPACE = "pipeshub"

# Group and version -> kind: plural. Every kind the chart renders or looks up.
KINDS = {
    "v1": {"Secret": "secrets", "ConfigMap": "configmaps", "Service": "services", "ServiceAccount": "serviceaccounts",
           "PersistentVolumeClaim": "persistentvolumeclaims", "Pod": "pods", "Namespace": "namespaces"},
    "apps/v1": {"Deployment": "deployments", "StatefulSet": "statefulsets", "DaemonSet": "daemonsets"},
    "batch/v1": {"Job": "jobs", "CronJob": "cronjobs"},
    "policy/v1": {"PodDisruptionBudget": "poddisruptionbudgets"},
    "autoscaling/v2": {"HorizontalPodAutoscaler": "horizontalpodautoscalers"},
    "networking.k8s.io/v1": {"Ingress": "ingresses", "NetworkPolicy": "networkpolicies"},
    "rbac.authorization.k8s.io/v1": {"Role": "roles", "RoleBinding": "rolebindings"},
}


class Api(BaseHTTPRequestHandler):
    """Discovery, one Helm release and the live Ingress. Everything else is not found; nothing can be written."""

    def log_message(self, *args) -> None:
        pass

    def answer(self, body: dict, code: int = 200) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
        url = urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        if url.path == "/version":
            return self.answer({"major": "1", "minor": "33", "gitVersion": "v1.33.0"})
        if url.path == "/api":
            return self.answer({"kind": "APIVersions", "versions": ["v1"]})
        if url.path == "/apis":
            groups = []
            for name in KINDS:
                if "/" in name:
                    version = {"groupVersion": name, "version": name.split("/")[1]}
                    groups.append({"name": name.split("/")[0], "versions": [version], "preferredVersion": version})
            return self.answer({"kind": "APIGroupList", "apiVersion": "v1", "groups": groups})
        group = "/".join(parts[1:2] if parts[0] == "api" else parts[1:3])
        rest = parts[2:] if parts[0] == "api" else parts[3:]
        if group in KINDS and not rest:
            return self.answer({"kind": "APIResourceList", "apiVersion": "v1", "groupVersion": group, "resources": [
                {"name": plural, "singularName": kind.lower(), "kind": kind, "namespaced": kind != "Namespace",
                 "verbs": ["get", "list", "create", "patch"]} for kind, plural in KINDS[group].items()]})
        if rest[:1] == ["namespaces"] and len(rest) > 2:
            rest = rest[2:]
        if len(rest) == 1:
            selector = parse_qs(url.query).get("labelSelector", [""])[0]
            items = [self.server.release] if self.server.release and rest == ["secrets"] and "owner=helm" in selector else []
            kind = next((k for k, plural in KINDS.get(group, {}).items() if plural == rest[0]), "")
            return self.answer({"kind": f"{kind}List", "apiVersion": group, "metadata": {}, "items": items})
        if rest == ["ingresses", "pipeshub-ai"] and self.server.ingress:
            return self.answer(self.server.ingress)
        return self.answer({"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "NotFound",
                            "message": "not found", "code": 404}, 404)

    def refuse(self) -> None:
        self.server.writes.append(f"{self.command} {self.path}")
        self.answer({"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": 405}, 405)

    do_POST = do_PUT = do_PATCH = do_DELETE = refuse  # noqa: N815


def flat(value, at: str = "") -> dict[str, object]:
    """Every leaf under its path; an empty map or list is a leaf."""
    if isinstance(value, (dict, list)) and value:
        pairs = value.items() if isinstance(value, dict) else enumerate(value)
        return {k: v for key, child in pairs for k, v in flat(child, f"{at}/{key}").items()}
    return {at: value}


def upgrades(text: str) -> list[str]:
    """The bash blocks that upgrade an installed release (an `--install` command brings all its values)."""
    return [code for code in re.findall(r"```bash\n(.*?)```", text, re.S)
            if re.search(r"helm upgrade (?!--install)\S*pipeshub-ai\b", code)]


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class EksUpgrades(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)
        cls.tmp = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.api = ThreadingHTTPServer(("127.0.0.1", 0), Api)
        cls.api.writes, cls.api.release, cls.api.ingress = [], None, None
        cls.addClassCleanup(cls.api.server_close)
        cls.addClassCleanup(cls.api.shutdown)
        threading.Thread(target=cls.api.serve_forever, daemon=True).start()
        config = {"apiVersion": "v1", "kind": "Config", "current-context": "local",
                  "clusters": [{"name": "local", "cluster": {"server": f"http://127.0.0.1:{cls.api.server_port}"}}],
                  "contexts": [{"name": "local", "context": {"cluster": "local", "user": "local"}}],
                  "users": [{"name": "local", "user": {}}]}
        (cls.tmp / "kubeconfig").write_text(yaml.safe_dump(config), encoding="utf-8")
        # Only the stand-in can be reached: no kubeconfig, Helm setting or AWS login of the machine is passed on.
        (cls.tmp / "kubeconfig").chmod(0o600)
        cls.env = {"PATH": os.environ["PATH"], "HOME": str(cls.tmp), "KUBECONFIG": str(cls.tmp / "kubeconfig")}
        # What an operator may have set through PIPESHUB_EXTRA_VALUES, on top of the presets.
        (cls.tmp / "own.yaml").write_text(yaml.safe_dump({
            "image": {"repository": "registry.example.com/pipeshub-ai", "capabilities": "none"},
            "ingress": {"annotations": {ALB + "ssl-policy": "ELBSecurityPolicy-TLS13-1-3-2021-06",
                                        ALB + "inbound-cidrs": "10.0.0.0/8,192.168.0.0/16"}},
            "redis": {"builtin": {"resources": {"limits": {"memory": "4Gi"}}}},
            "networkPolicy": {"extraEgress": [{"to": [{"ipBlock": {"cidr": "10.0.0.0/16"}}]}]},
            "nodeSelector": {"example.com/pool": "pipeshub"},
        }), encoding="utf-8")

    def installed(self, *files: object, **annotations: str) -> dict:
        """Puts a release into the stand-in, installed as install.sh does it, and returns its values."""
        self.api.release = self.api.ingress = None
        args = [a for f in files for a in ("-f", str(f))]
        for key in ("global.storageClass", "mongodb.persistence.storageClass", "redis.persistence.storageClass",
                    "qdrant.persistence.storageClass", "neo4j.persistence.storageClass"):
            args += ["--set-string", f"{key}=encrypted-gp3"]
        if CHART / SINGLE_AZ in files:
            for key in ("", "mongodb.builtin.", "redis.builtin.", "qdrant.", "neo4j."):
                args += ["--set-string", rf"{key}nodeSelector.topology\.kubernetes\.io/zone=us-east-1a"]
        for name, value in {"certificate-arn": "arn:aws:acm:one", **annotations}.items():
            args += ["--set-string", rf"ingress.annotations.alb\.ingress\.kubernetes\.io/{name}={value}"]
        made = subprocess.run(
            ["helm", "install", "pipeshub-ai", str(CHART), "-n", NAMESPACE, "--dry-run=client",
             "--disable-openapi-validation", "-o", "json", *args,
             "--set", "secretManagement.existingSecrets.enabled=true",
             "--set", "secretManagement.existingSecrets.appSecretName=pipeshub-ai-secrets",
             "--set", f"config.frontendPublicUrl=https://{HOST}", "--set", f"config.allowedOrigins=https://{HOST}",
             "--set", "sandbox.dind.enabled=true", "--set", "config.sandboxMode=docker",
             "--set", f"ingress.hosts[0].host={HOST}", "--set", "ingress.hosts[0].paths[0].path=/",
             "--set", "ingress.hosts[0].paths[0].pathType=Prefix"],
            env=self.env, capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(made.returncode, 0, made.stderr)
        release = json.loads(made.stdout)
        release["info"]["status"] = "deployed"
        stored = base64.b64encode(base64.b64encode(gzip.compress(json.dumps(release).encode()))).decode()
        self.api.release = {
            "kind": "Secret", "apiVersion": "v1", "type": "helm.sh/release.v1", "data": {"release": stored},
            "metadata": {"name": "sh.helm.release.v1.pipeshub-ai.v1", "namespace": NAMESPACE, "labels": {
                "name": "pipeshub-ai", "owner": "helm", "status": "deployed", "version": "1"}}}
        self.api.ingress = self.ingress(release)
        self.api.ingress["metadata"].update(namespace=NAMESPACE, annotations={
            **self.api.ingress["metadata"]["annotations"],
            "meta.helm.sh/release-name": "pipeshub-ai", "meta.helm.sh/release-namespace": NAMESPACE})
        return release["config"]

    @staticmethod
    def ingress(release: dict) -> dict:
        (found,) = [d for d in yaml.safe_load_all(release["manifest"]) if d and d["kind"] == "Ingress"]
        return found

    def upgrade(self, code: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        """Runs a documented block. Its helm is the real one, asked for a dry run that reads the stand-in."""
        seen = self.tmp / "args"
        stub = (f"helm() {{ printf '%s\\0' \"$@\" >'{seen}'; "
                "command helm \"$@\" --dry-run=server --disable-openapi-validation -o json; }\n")
        done = subprocess.run(["bash", "-c", stub + code], cwd=REPO, capture_output=True, text=True, timeout=300,
                              check=False, env={**self.env, "NAMESPACE": NAMESPACE, "PIPESHUB_HOST": HOST})
        return done, seen.read_text(encoding="utf-8").split("\0")[:-1]

    def upgrade_args(self, code: str) -> list[str]:
        """The arguments a documented block gives to helm, without running it."""
        done = subprocess.run(["bash", "-c", "helm() { printf '%s\\0' \"$@\"; }\n" + code], capture_output=True, text=True,
                              timeout=60, check=True, env={**self.env, "NAMESPACE": NAMESPACE, "PIPESHUB_HOST": HOST})
        return done.stdout.split("\0")[:-1]

    @staticmethod
    def named(args: list[str]) -> dict[str, str]:
        """What --set and --set-string name, as paths of `flat`, with the value given."""
        found = {}
        for flag, given in zip(args, args[1:]):
            if flag in ("--set", "--set-string"):
                key, value = given.split("=", 1)
                key = re.sub(r"\[(\d+)\]", r".\1", key)
                found["/" + "/".join(p.replace("\\.", ".") for p in re.split(r"(?<!\\)\.", key))] = value
        return found

    INSTALLS = {
        "new cluster": (CHART / PRESET,),
        "existing cluster": (CHART / PRESET, CHART / SINGLE_AZ),
    }

    def test_the_guides_upgrades_change_only_what_they_name(self) -> None:
        commands = upgrades(GUIDE)
        for key in ("/ingress/hosts/1/host", "/config/connectorPublicBackend", "/image/tag", "/config/sandboxDockerImage"):
            self.assertTrue(any(key in self.named(self.upgrade_args(code)) for code in commands), key)
        for install, presets in self.INSTALLS.items():
            for own in ((), (self.tmp / "own.yaml",)):
                extra = {} if own else {"inbound-cidrs": "203.0.113.0/24"}
                before = flat(self.installed(*presets, *own, **extra))
                for code in commands:
                    with self.subTest(install=install, own=bool(own), command=code):
                        done, args = self.upgrade(code)
                        self.assertEqual(done.returncode, 0, done.stderr)
                        after = flat(json.loads(done.stdout)["config"])
                        changed = {k for k in before.keys() | after.keys()
                                   if before.get(k, "absent") != after.get(k, "absent")}
                        named = self.named(args)
                        self.assertEqual(changed - named.keys(), set())
                        self.assertTrue(named)
                        for key, value in named.items():
                            self.assertEqual(str(after.get(key)), value, key)
                        scheme = self.ingress(json.loads(done.stdout))["metadata"]["annotations"][ALB + "scheme"]
                        self.assertEqual(scheme, "internal" if "existing" in install else "internet-facing")
        self.assertEqual(self.api.writes, [])

    # Until 2026-12 the guide passed the preset again.
    OLD = (f'helm upgrade pipeshub-ai ./deployment/helm/pipeshub-ai -n "$NAMESPACE" '
           f"-f ./deployment/helm/pipeshub-ai/{PRESET} --reset-then-reuse-values")

    def annotate(self, **annotations: str) -> str:
        return "".join(rf" --set-string 'ingress.annotations.alb\.ingress\.kubernetes\.io/{k.replace('_', '-')}={v}'"
                       for k, v in annotations.items())

    def assert_refused(self, code: str) -> None:
        done, _ = self.upgrade(code)
        self.assertNotEqual(done.returncode, 0, code)
        self.assertIn("internal load balancer of release pipeshub-ai internet-facing", done.stderr)

    def test_an_internal_load_balancer_does_not_become_public_unasked(self) -> None:
        for kept in ({}, {"inbound-cidrs": "10.0.0.0/8"}, {"security-groups": "sg-1"}):
            with self.subTest(kept=kept):
                self.installed(*self.INSTALLS["existing cluster"], **kept)
                self.assert_refused(self.OLD)
        # The same groups in another order are not a choice either.
        self.installed(*self.INSTALLS["existing cluster"], **{"security-groups": "sg-1\\,sg-2"})
        self.assert_refused(self.OLD + self.annotate(security_groups="sg-2\\, sg-1"))
        # Ranges have no effect beside the security groups the internal load balancer already had.
        self.assert_refused(self.OLD + self.annotate(inbound_cidrs="203.0.113.0/24"))

    def test_a_load_balancer_without_a_scheme_is_internal(self) -> None:
        self.installed(*self.INSTALLS["existing cluster"])
        del self.api.ingress["metadata"]["annotations"][ALB + "scheme"]
        self.assert_refused(self.OLD)

    def test_a_chosen_or_already_public_load_balancer_is_upgraded(self) -> None:
        self.installed(*self.INSTALLS["existing cluster"])
        internal = self.api.ingress
        public = {**internal, "metadata": {**internal["metadata"], "annotations": {
            **internal["metadata"]["annotations"], ALB + "scheme": "internet-facing"}}}
        nginx = {**internal, "metadata": {**internal["metadata"], "annotations": {
            k: v for k, v in internal["metadata"]["annotations"].items() if not k.startswith(ALB)}},
            "spec": {**internal["spec"], "ingressClassName": "nginx"}}
        cases = (
            ("ranges", internal, {"inbound_cidrs": "203.0.113.0/24"}, ""),
            ("everyone", internal, {"inbound_cidrs": "0.0.0.0/0"}, ""),
            ("security groups", internal, {"security_groups": "sg-1"}, ""),
            ("already public", public, {}, ""),
            ("no Ingress yet", None, {}, ""),
            ("from another controller", nginx, {}, ""),
            ("with another controller", nginx, {}, " --set ingress.className=nginx"),
        )
        for name, live, chosen, args in cases:
            with self.subTest(name):
                self.api.ingress = live
                done, _ = self.upgrade(self.OLD + self.annotate(**chosen) + args)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("internet-facing", json.dumps(self.ingress(json.loads(done.stdout))))


if __name__ == "__main__":
    unittest.main()
