"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

TLS to the data stores (storeTls, redis.builtin.tls, mongodb.builtin.tls, neo4j.tls, qdrant.tls):

- ST-1: with TLS on, the chart's Redis serves TLS only (no plaintext port, replication over TLS, TLS 1.2 and 1.3) and
  its probes speak TLS; MongoDB runs requireTLS with TLS 1.0 and 1.1 disabled, from a certificate and key the init
  container joins into one file, and the replica-set job connects over TLS.
- ST-2: every client pod mounts the CA, Redis is reached with rediss:// and server verification on, and MONGO_URI
  carries tls=true and the CA file.
- ST-3: TLS on without a server certificate or without a CA, or with server verification off, is refused at render.
- ST-4: with TLS off nothing changes: no CA volume, plaintext URLs, REDIS_TLS_ENABLED false.
- ST-5: with TLS on, Neo4j requires TLS on Bolt (TLS 1.2 and 1.3, its own certificate, no client certificate) and its
  plaintext HTTP connector is off; Qdrant serves REST and gRPC over TLS, its peers talk TLS by https:// names, its
  liveness probe speaks HTTPS and its readiness probe asks over TLS.
- ST-6: the app reaches Neo4j by bolt:// with NEO4J_TLS_* naming the CA and verification on, and Qdrant with
  QDRANT_TLS_* naming the CA; a certificate or CA missing, or extraEnv overriding those settings, is refused, and so
  is a neo4j.env or qdrant.env key that would replace the server's TLS listener settings.
- ST-7: the certificate names values.yaml documents are the Service names the clients dial.

The checks render the chart (skipped when helm is not on PATH).
"""

import re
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
    "--set", "qdrant.replicaCount=2",
]
TLS = [
    "--set", "storeTls.ca.secretName=store-ca",
    "--set", "redis.builtin.tls.enabled=true", "--set", "redis.builtin.tls.certSecretName=redis-cert",
    "--set", "mongodb.builtin.tls.enabled=true", "--set", "mongodb.builtin.tls.certSecretName=mongo-cert",
    "--set", "neo4j.tls.enabled=true", "--set", "neo4j.tls.certSecretName=neo4j-cert",
    "--set", "qdrant.tls.enabled=true", "--set", "qdrant.tls.certSecretName=qdrant-cert",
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

    def test_st5_neo4j_requires_tls_on_bolt(self) -> None:
        doc = workload(self.on, "StatefulSet", "ci-pipeshub-ai-neo4j")
        neo4j = container(doc, "neo4j")
        values = env(neo4j)
        self.assertEqual(values["NEO4J_server_bolt_tls__level"], "REQUIRED")
        self.assertEqual(values["NEO4J_dbms_ssl_policy_bolt_enabled"], "true")
        self.assertEqual(values["NEO4J_dbms_ssl_policy_bolt_base__directory"], "/etc/pipeshub/neo4j-tls")
        self.assertEqual((values["NEO4J_dbms_ssl_policy_bolt_private__key"],
                          values["NEO4J_dbms_ssl_policy_bolt_public__certificate"]), ("tls.key", "tls.crt"))
        self.assertEqual(values["NEO4J_dbms_ssl_policy_bolt_client__auth"], "NONE")
        self.assertEqual(values["NEO4J_dbms_ssl_policy_bolt_tls__versions"], "TLSv1.2,TLSv1.3")
        self.assertEqual(values["NEO4J_server_http_enabled"], "false")
        self.assertNotIn("NEO4J_dbms_connector_http_advertised__address", values)
        self.assertNotIn(7474, [p["containerPort"] for p in neo4j["ports"]])
        self.assertEqual(mounts(neo4j)["neo4j-tls"], "/etc/pipeshub/neo4j-tls")
        self.assertEqual(volumes(doc)["neo4j-tls"]["secret"]["secretName"], "neo4j-cert")
        for name in ("ci-pipeshub-ai-neo4j", "ci-pipeshub-ai-neo4j-headless"):
            self.assertNotIn(7474, [p["port"] for p in workload(self.on, "Service", name)["spec"]["ports"]], name)
        self.assertEqual(neo4j["readinessProbe"]["tcpSocket"]["port"], 7687)

    def test_st5_qdrant_serves_tls(self) -> None:
        doc = workload(self.on, "StatefulSet", "ci-pipeshub-ai-qdrant")
        qdrant = container(doc, "qdrant")
        values = env(qdrant)
        self.assertEqual(values["QDRANT__SERVICE__ENABLE_TLS"], "true")
        self.assertEqual(values["QDRANT__SERVICE__VERIFY_HTTPS_CLIENT_CERTIFICATE"], "false")
        self.assertEqual((values["QDRANT__TLS__CERT"], values["QDRANT__TLS__KEY"]),
                         ("/etc/pipeshub/qdrant-tls/tls.crt", "/etc/pipeshub/qdrant-tls/tls.key"))
        self.assertEqual(values["QDRANT__TLS__CA_CERT"], CA_PATH)
        self.assertEqual(values["QDRANT__CLUSTER__P2P__ENABLE_TLS"], "true")
        command = qdrant["command"][-1]
        self.assertIn('uri="https://${HOSTNAME}.', command)
        self.assertIn('--bootstrap "https://', command)
        self.assertNotIn("http://", command)
        self.assertEqual(qdrant["livenessProbe"]["httpGet"]["scheme"], "HTTPS")
        self.assertIn("openssl s_client", qdrant["readinessProbe"]["exec"]["command"][2])
        self.assertEqual(mounts(qdrant)["qdrant-tls"], "/etc/pipeshub/qdrant-tls")
        self.assertEqual(mounts(qdrant)["store-tls-ca"], "/etc/pipeshub/store-tls")
        self.assertEqual(volumes(doc)["qdrant-tls"]["secret"]["secretName"], "qdrant-cert")

    def test_st6_clients_verify_neo4j_and_qdrant_against_the_ca(self) -> None:
        values = env(container(workload(self.on, "Deployment", "ci-pipeshub-ai"), "pipeshub-ai"))
        self.assertTrue(values["NEO4J_URI"].startswith("bolt://"))
        self.assertEqual(values["NEO4J_TLS_ENABLED"], "true")
        self.assertEqual(values["NEO4J_TLS_CA_PATH"], CA_PATH)
        self.assertEqual(values["NEO4J_TLS_REJECT_UNAUTHORIZED"], "true")
        self.assertEqual(values["QDRANT_TLS_ENABLED"], "true")
        self.assertEqual(values["QDRANT_TLS_CA_PATH"], CA_PATH)

    def test_st6_neo4j_or_qdrant_tls_without_a_certificate_a_ca_or_with_overrides_is_refused(self) -> None:
        cases = {
            "neo4j.tls.certSecretName": [*TLS, "--set", "neo4j.tls.certSecretName="],
            "qdrant.tls.certSecretName": [*TLS, "--set", "qdrant.tls.certSecretName="],
            "neo4j.tls.enabled needs storeTls.ca": [
                "--set", "neo4j.tls.enabled=true", "--set", "neo4j.tls.certSecretName=neo4j-cert"],
            "qdrant.tls.enabled needs storeTls.ca": [
                "--set", "qdrant.tls.enabled=true", "--set", "qdrant.tls.certSecretName=qdrant-cert"],
            "extraEnv sets NEO4J_TLS_REJECT_UNAUTHORIZED": [
                *TLS, "--set", "extraEnv[0].name=NEO4J_TLS_REJECT_UNAUTHORIZED", "--set-string", "extraEnv[0].value=false"],
            "extraEnv sets QDRANT_TLS_CA_PATH": [
                *TLS, "--set", "extraEnv[0].name=QDRANT_TLS_CA_PATH", "--set", "extraEnv[0].value="],
        }
        for needle, args in cases.items():
            result = helm(*args, check=False)
            self.assertNotEqual(result.returncode, 0, needle)
            self.assertIn(needle, result.stderr)

    def test_st6_a_server_env_map_that_overrides_tls_is_refused(self) -> None:
        # The env maps render after the chart's TLS settings, and the last value of a repeated name wins.
        cases = {
            "neo4j.env sets NEO4J_server_bolt_tls__level": ["--set", "neo4j.env.NEO4J_server_bolt_tls__level=OPTIONAL"],
            "neo4j.env sets NEO4J_server_http_enabled": ["--set-string", "neo4j.env.NEO4J_server_http_enabled=true"],
            "neo4j.env sets NEO4J_dbms_ssl_policy_bolt_client__auth": [
                "--set", "neo4j.env.NEO4J_dbms_ssl_policy_bolt_client__auth=OPTIONAL"],
            "qdrant.env sets QDRANT__SERVICE__ENABLE_TLS": ["--set-string", "qdrant.env.QDRANT__SERVICE__ENABLE_TLS=false"],
            "qdrant.env sets QDRANT__TLS__CA_CERT": ["--set", "qdrant.env.QDRANT__TLS__CA_CERT=/tmp/other.crt"],
            "qdrant.env sets QDRANT__CLUSTER__P2P__ENABLE_TLS": [
                "--set-string", "qdrant.env.QDRANT__CLUSTER__P2P__ENABLE_TLS=false"],
        }
        for needle, args in cases.items():
            result = helm(*TLS, *args, check=False)
            self.assertNotEqual(result.returncode, 0, needle)
            self.assertIn(needle, result.stderr)
        # With TLS off the same keys are the operator's to set.
        helm("--set", "neo4j.env.NEO4J_server_bolt_tls__level=OPTIONAL",
             "--set-string", "qdrant.env.QDRANT__SERVICE__ENABLE_TLS=false")

    def test_st7_documented_certificate_names_are_the_rendered_service_names(self) -> None:
        # values.yaml lists the DNS SANs each server certificate needs; a name the clients do not dial fails
        # hostname verification.
        services = {d["metadata"]["name"] for d in self.on if d["kind"] == "Service"}
        text = (CHART / "values.yaml").read_text()
        # Each list follows "as DNS SANs:", one comment line each, indented further than the comment.
        lists = re.findall(r"as DNS SANs:\n((?:\s*#   .*\n)+)", text)
        names = {n for block in lists for n in re.findall(r"(?:\*\.)?(<(?:release|fullname)>-[a-z0-9-]+)", block)}
        self.assertEqual(len(lists), 4, "the Redis, MongoDB, Qdrant and Neo4j certificate lists")
        self.assertGreaterEqual(len(names), 6, names)
        for name in names:
            rendered = name.replace("<release>", "ci").replace("<fullname>", "ci-pipeshub-ai")
            self.assertIn(rendered, services, name)

    def test_st6_neo4j_and_qdrant_off_change_nothing(self) -> None:
        values = env(container(workload(self.off, "Deployment", "ci-pipeshub-ai"), "pipeshub-ai"))
        for name in ("NEO4J_TLS_ENABLED", "NEO4J_TLS_CA_PATH", "QDRANT_TLS_ENABLED", "QDRANT_TLS_CA_PATH"):
            self.assertNotIn(name, values)
        neo4j = container(workload(self.off, "StatefulSet", "ci-pipeshub-ai-neo4j"), "neo4j")
        self.assertNotIn("NEO4J_server_bolt_tls__level", env(neo4j))
        self.assertIn(7474, [p["containerPort"] for p in neo4j["ports"]])
        qdrant = container(workload(self.off, "StatefulSet", "ci-pipeshub-ai-qdrant"), "qdrant")
        self.assertNotIn("QDRANT__SERVICE__ENABLE_TLS", env(qdrant))
        self.assertNotIn("scheme", qdrant["livenessProbe"]["httpGet"])
        self.assertIn('uri="http://${HOSTNAME}.', qdrant["command"][-1])

    def test_st8_tls_with_a_read_only_root_keeps_both_sets_of_volumes(self) -> None:
        # The certificate volumes and the read-only root's writable directories are both added to one volumes list;
        # Qdrant opens that list only when TLS is off, so either half can drop or duplicate the other.
        docs = render(*TLS, "--set", "storeSecurity.readOnlyRootFilesystem=true",
                      "--set", "neo4j.podSecurityContext.runAsUser=7474")
        expected = {
            "ci-mongodb": {"mongodb-tls", "store-tls-ca", "tmp", "configdb"},
            "ci-pipeshub-ai-neo4j": {"neo4j-tls", "conf", "run", "tmp"},
            "ci-pipeshub-ai-qdrant": {"qdrant-tls", "store-tls-ca", "snapshots", "tmp"},
        }
        for name, wanted in expected.items():
            doc = workload(docs, "StatefulSet", name)
            spec = doc["spec"]["template"]["spec"]
            volumes = [v["name"] for v in spec.get("volumes", [])]
            self.assertEqual(len(volumes), len(set(volumes)), (name, volumes))
            claims = {c["metadata"]["name"] for c in doc["spec"].get("volumeClaimTemplates", [])}
            mounted = set()
            for c in [*spec.get("initContainers", []), *spec["containers"]]:
                for m in c.get("volumeMounts", []):
                    self.assertIn(m["name"], {*volumes, *claims}, (name, c["name"]))
                    mounted.add(m["name"])
            self.assertLessEqual(wanted, mounted, name)


if __name__ == "__main__":
    unittest.main()
