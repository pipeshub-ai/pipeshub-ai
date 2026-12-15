"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

TLS to the data stores (storeTls, redis.builtin.tls, mongodb.builtin.tls):

- ST-1: with TLS on, the chart's Redis serves TLS only (no plaintext port, replication over TLS, TLS 1.2 and 1.3) and
  its probes speak TLS; MongoDB runs requireTLS with TLS 1.0 and 1.1 disabled, from a certificate and key the init
  container joins into one file, and the replica-set job connects over TLS.
- ST-2: every client pod mounts the CA, Redis is reached with rediss:// and server verification on, and MONGO_URI
  carries tls=true and the CA file.
- ST-3: TLS on without a server certificate or without a CA, or with server verification off, is refused at render.
- ST-4: with TLS off nothing changes: no CA volume, plaintext URLs, REDIS_TLS_ENABLED false.

The checks render the chart (skipped when helm is not on PATH).
"""

import shutil
import subprocess
import unittest

import yaml

from test_node_logging import CHART
from test_operator_settings import BASE

CA_PATH = "/etc/pipeshub/store-tls/ca.crt"
BUILTIN = [
    "-f", "values-local.yaml",
    "--set", "mongodb.enabled=false", "--set", "mongodb.builtin.enabled=true",
    "--set", "redis.enabled=false", "--set", "redis.builtin.enabled=true", "--set", "redis.replica.replicaCount=1",
]
TLS = [
    "--set", "storeTls.ca.secretName=store-ca",
    "--set", "redis.builtin.tls.enabled=true", "--set", "redis.builtin.tls.certSecretName=redis-cert",
    "--set", "mongodb.builtin.tls.enabled=true", "--set", "mongodb.builtin.tls.certSecretName=mongo-cert",
]


def helm(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", "ci", ".", *BASE, *BUILTIN, *args],
        cwd=CHART, check=check, capture_output=True, text=True, timeout=120,
    )


def render(*args: str) -> list[dict]:
    return [d for d in yaml.safe_load_all(helm(*args).stdout) if d]


def workload(docs: list[dict], kind: str, name: str) -> dict:
    (doc,) = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    return doc


def container(doc: dict, name: str) -> dict:
    spec = doc["spec"]["template"]["spec"]
    (found,) = [c for c in [*spec.get("initContainers", []), *spec["containers"]] if c["name"] == name]
    return found


def env(c: dict) -> dict[str, str]:
    return {e["name"]: e.get("value") for e in c.get("env", [])}


def mounts(c: dict) -> dict[str, str]:
    return {m["name"]: m["mountPath"] for m in c.get("volumeMounts", [])}


def volumes(doc: dict) -> dict[str, dict]:
    return {v["name"]: v for v in doc["spec"]["template"]["spec"].get("volumes", [])}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class HelmStoreTls(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", "."], cwd=CHART, check=True, capture_output=True, timeout=120)
        cls.on = render(*TLS)
        cls.off = render()

    def test_st1_redis_serves_tls_only(self) -> None:
        for name in ("ci-redis-master", "ci-redis-replicas"):
            doc = workload(self.on, "StatefulSet", name)
            redis = container(doc, "redis")
            command = redis["command"][-1]
            for flag in ("--port 0", "--tls-port 6379", "--tls-replication yes", '--tls-protocols "TLSv1.2 TLSv1.3"',
                         f"--tls-ca-cert-file {CA_PATH}", "--tls-cert-file /etc/pipeshub/redis-tls/tls.crt"):
                self.assertIn(flag, command, name)
            self.assertEqual(redis["readinessProbe"]["exec"]["command"], ["redis-cli", "--tls", "--cacert", CA_PATH, "ping"])
            self.assertEqual(volumes(doc)["redis-tls"]["secret"]["secretName"], "redis-cert")
            self.assertEqual(mounts(redis)["store-tls-ca"], "/etc/pipeshub/store-tls")

    def test_st1_mongodb_requires_tls(self) -> None:
        doc = workload(self.on, "StatefulSet", "ci-mongodb")
        command = container(doc, "mongodb")["command"][-1]
        for flag in ("--tlsMode requireTLS", "--tlsCertificateKeyFile /keyfile/server.pem", f'--tlsCAFile "{CA_PATH}"',
                     "--tlsDisabledProtocols TLS1_0,TLS1_1"):
            self.assertIn(flag, command)
        init = container(doc, "keyfile")
        self.assertIn("cat /tls-secret/tls.crt /tls-secret/tls.key > /keyfile/server.pem", init["command"][-1])
        self.assertEqual(volumes(doc)["mongodb-tls"]["secret"]["secretName"], "mongo-cert")
        job = workload(self.on, "Job", "ci-mongodb-initiate-1")
        initiate = container(job, "initiate")
        self.assertEqual(env(initiate)["MONGOSH_TLS"], f"--tls --tlsCAFile {CA_PATH}")
        self.assertIn("$MONGOSH_TLS", initiate["command"][-1])
        self.assertIn("store-tls-ca", mounts(initiate))

    def test_st2_clients_verify_the_stores_against_the_ca(self) -> None:
        doc = workload(self.on, "Deployment", "ci-pipeshub-ai")
        app = container(doc, "pipeshub-ai")
        values = env(app)
        self.assertEqual(values["REDIS_TLS_ENABLED"], "true")
        self.assertEqual(values["REDIS_TLS_REJECT_UNAUTHORIZED"], "true")
        self.assertEqual(values["REDIS_TLS_CA_PATH"], CA_PATH)
        self.assertTrue(values["REDIS_URL"].startswith("rediss://"))
        self.assertIn(f"&tls=true&tlsCAFile={CA_PATH}", values["MONGO_URI"])
        self.assertEqual(mounts(app)["store-tls-ca"], "/etc/pipeshub/store-tls")
        ca = volumes(doc)["store-tls-ca"]["secret"]
        self.assertEqual((ca["secretName"], ca["items"]), ("store-ca", [{"key": "ca.crt", "path": "ca.crt"}]))

    def test_st3_tls_without_a_certificate_or_a_ca_is_refused(self) -> None:
        cases = {
            "redis.builtin.tls.certSecretName": [*TLS, "--set", "redis.builtin.tls.certSecretName="],
            "mongodb.builtin.tls.certSecretName": [*TLS, "--set", "mongodb.builtin.tls.certSecretName="],
            "storeTls.ca": [*TLS, "--set", "storeTls.ca.secretName="],
            "redis.clientTls.rejectUnauthorized=false": [*TLS, "--set", "redis.clientTls.rejectUnauthorized=false"],
        }
        for needle, args in cases.items():
            result = helm(*args, check=False)
            self.assertNotEqual(result.returncode, 0, needle)
            self.assertIn(needle, result.stderr)

    def test_st4_off_changes_nothing(self) -> None:
        app = container(workload(self.off, "Deployment", "ci-pipeshub-ai"), "pipeshub-ai")
        values = env(app)
        self.assertEqual(values["REDIS_TLS_ENABLED"], "false")
        self.assertEqual(values["REDIS_TLS_CA_PATH"], "")
        self.assertTrue(values["REDIS_URL"].startswith("redis://"))
        self.assertNotIn("tls=true", values["MONGO_URI"])
        self.assertNotIn("store-tls-ca", mounts(app))
        redis = container(workload(self.off, "StatefulSet", "ci-redis-master"), "redis")
        self.assertNotIn("--tls-port", redis["command"][-1])
        self.assertEqual(redis["readinessProbe"]["exec"]["command"], ["redis-cli", "ping"])


if __name__ == "__main__":
    unittest.main()
