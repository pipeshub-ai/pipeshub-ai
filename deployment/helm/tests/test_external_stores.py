"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

Stores the operator runs (mongodb/neo4j/qdrant/kafka .external, redis.external): no bundled
resources for them, the app and jobs get their address, passwords come only from Secrets, and what cannot work is
refused. The checks render the chart (skipped when helm is not on PATH).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml
from test_node_logging import CHART, SECRETS

PARSING = ["--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log"]
# No release has this capability yet: a build that does is named by its own tag.
NEWER = ["--set", "image.tag=1.4.0", "--set",
         "image.capabilities=sandbox-broker\\,secret-key-file\\,agent-harness\\,external-store-tls"]
CA = ["--set", "storeTls.ca.secretName=ca"]
MONGO = ["--set", "mongodb.enabled=false", "--set", "mongodb.external.enabled=true", "--set", "mongodb.external.existingSecret=my-mongo"]
NEO4J = ["--set", "neo4j.enabled=false", "--set", "neo4j.external.enabled=true", "--set", "neo4j.external.existingSecret=my-neo",
         "--set", "neo4j.external.uri=neo4j+s://graph.example.com:7687"]
QDRANT = ["--set", "qdrant.external.enabled=true", "--set", "qdrant.external.existingSecret=my-qdrant",
          "--set", "qdrant.external.host=vectors.example.com", "--set", "qdrant.external.tls.enabled=true", *NEWER]
KAFKA = ["--set", "messageBroker.type=kafka", "--set", "kafka.external.enabled=true",
         "--set", "kafka.external.brokers=k1.example.com:9096", "--set", "kafka.external.existingSecret=my-kafka"]
REDIS = ["--set", "redis.enabled=false", "--set", "redis.external.enabled=true", "--set", "redis.external.host=cache.example.com",
         "--set", "redis.external.existingSecret=my-redis", "--set", "redis.auth.password="]


_scratch: tempfile.TemporaryDirectory | None = None
SCRATCH = Path()


def setUpModule() -> None:
    global _scratch, SCRATCH
    if not shutil.which("helm"):
        return
    _scratch = tempfile.TemporaryDirectory()
    shutil.copytree(CHART.parent / "vendor", Path(_scratch.name) / "vendor")
    SCRATCH = Path(_scratch.name) / "pipeshub-ai"
    shutil.copytree(CHART, SCRATCH, ignore=shutil.ignore_patterns("charts"))
    subprocess.run(["helm", "dependency", "build", "."], cwd=SCRATCH, check=True, capture_output=True, timeout=120)


def tearDownModule() -> None:
    if _scratch:
        _scratch.cleanup()


def helm(*args: str, chart: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", "template", "ci", str(chart or SCRATCH), *SECRETS, *args],
                          capture_output=True, text=True, timeout=120, check=False)


def render(*args: str) -> list[dict]:
    result = helm(*args)
    if result.returncode:
        raise AssertionError(result.stderr)
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def pods(docs: list[dict]) -> dict[str, dict]:
    return {d["metadata"]["name"]: d["spec"]["template"]["spec"] for d in docs
            if d["kind"] in ("Deployment", "StatefulSet", "Job")}


def env(pod: dict) -> dict[str, dict]:
    entries = pod["containers"][0]["env"]
    names = [e["name"] for e in entries]
    assert len(names) == len(set(names)), [n for n in names if names.count(n) > 1]
    return {e["name"]: e for e in entries}


def secret_ref(entry: dict) -> tuple[str, str]:
    ref = entry["valueFrom"]["secretKeyRef"]
    return ref["name"], ref["key"]


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class ExternalStoreTest(unittest.TestCase):
    def check(self, args: list[str], store: str, expected: dict[str, object]) -> None:
        docs = render(*args, *PARSING)
        left = [f"{d['kind']}/{d['metadata']['name']}" for d in docs if re.search(store, d["metadata"]["name"])]
        self.assertEqual(left, [])
        for name in ("ci-pipeshub-ai", "ci-pipeshub-ai-parsing"):
            got = env(pods(docs)[name])
            for key, value in expected.items():
                actual = secret_ref(got[key]) if isinstance(value, tuple) else got[key].get("value")
                self.assertEqual(actual, value, f"{name} {key}")

    def test_each_external_store(self) -> None:
        self.check(MONGO, "-mongodb", {"MONGO_URI": ("my-mongo", "mongodb-uri"), "REPLICA_SET_AVAILABLE": "true"})
        self.check(NEO4J, "-neo4j", {"NEO4J_URI": "neo4j+s://graph.example.com:7687",
                                     "NEO4J_PASSWORD": ("my-neo", "neo4j-password"), "DATA_STORE": "neo4j"})
        self.check(QDRANT, "-qdrant", {"QDRANT_HOST": "vectors.example.com", "QDRANT_TLS_ENABLED": "true",
                                       "QDRANT_API_KEY": ("my-qdrant", "qdrant-api-key")})
        self.check(KAFKA, "-kafka|-zookeeper", {"KAFKA_BROKERS": "k1.example.com:9096", "KAFKA_SSL": "true",
                                                "KAFKA_PASSWORD": ("my-kafka", "password")})
        self.check(REDIS, "-redis", {"REDIS_HOST": "cache.example.com", "REDIS_PASSWORD": ("my-redis", "redis-password")})

    def test_private_cas_and_credentials_reach_the_clients(self) -> None:
        got = env(pods(render(*QDRANT, *NEO4J, *NEWER, *CA, "--set", "neo4j.external.tls.enabled=true",
                              "--set", "neo4j.external.uri=neo4j://graph.example.com:7687"))["ci-pipeshub-ai"])
        for key in ("QDRANT_TLS_CA_PATH", "NEO4J_TLS_CA_PATH"):
            self.assertEqual(got[key]["value"], "/etc/pipeshub/store-tls/ca.crt", key)
        got = env(pods(render(*KAFKA))["ci-pipeshub-ai"])
        self.assertEqual(got["KAFKA_SASL_MECHANISM"]["value"], "scram-sha-512")
        self.assertEqual(secret_ref(got["KAFKA_USERNAME"]), ("my-kafka", "username"))
        got = env(pods(render(*REDIS, "--set", "redis.external.passwordKey=token"))["ci-pipeshub-ai"])
        self.assertEqual(secret_ref(got["REDIS_PASSWORD"]), ("my-redis", "token"))

    def test_reused_values_without_the_new_defaults(self) -> None:
        got = env(pods(render(*MONGO, *KAFKA, "--set", "mongodb.external.replicaSet=null", "--set", "kafka.external.ssl=null",
                              "--set", "kafka.external.saslMechanism=null"))["ci-pipeshub-ai"])
        self.assertEqual((got["REPLICA_SET_AVAILABLE"]["value"], got["KAFKA_SSL"]["value"],
                          got["KAFKA_SASL_MECHANISM"]["value"]), ("true", "true", "scram-sha-512"))

    def test_no_password_in_a_value_or_argument(self) -> None:
        for args in (MONGO + NEO4J + QDRANT + KAFKA + REDIS,):
            for name, pod in pods(render(*args)).items():
                for c in [*pod.get("initContainers", []), *pod["containers"]]:
                    for e in c.get("env", []):
                        value = str(e.get("value", ""))
                        if "PASSWORD" in e["name"] or "API_KEY" in e["name"] or e["name"] == "MONGO_URI":
                            self.assertEqual(value, "", f"{name} {e['name']}")
                        for password in re.findall(r"://[^/:@]*:([^@]*)@", value):
                            self.assertRegex(password, r"^\$\([A-Z_]+\)$", f"{name} {e['name']}")
        secrets = [d for d in render(*QDRANT, *MONGO, *REDIS) if d["kind"] == "Secret" and d["metadata"]["name"] == "ci-pipeshub-ai-secrets"]
        self.assertFalse({"qdrant-api-key", "redis-password", "mongodb-password"} & set(secrets[0]["data"]))

    def test_refusals_name_the_value(self) -> None:
        off = ["--set", "mongodb.external.existingSecret="]
        cases = [
            (MONGO + off, "mongodb.external.existingSecret"),
            (NEO4J + ["--set", "neo4j.external.uri="], "neo4j.external.uri"),
            (NEO4J + ["--set", "neo4j.external.existingSecret="], "neo4j.external.existingSecret"),
            (QDRANT + ["--set", "qdrant.external.host="], "qdrant.external.host"),
            (QDRANT + ["--set", "qdrant.external.existingSecret="], "qdrant.external.existingSecret"),
            (KAFKA + ["--set", "kafka.external.brokers="], "kafka.external.brokers"),
            (KAFKA + ["--set", "kafka.external.existingSecret="], "kafka.external.existingSecret"),
            (REDIS + ["--set", "redis.external.existingSecret="], "redis.auth.password"),
            (QDRANT + ["--set", "qdrant.external.host=https://q.example.com:6333"], "qdrant.external.host"),
            (NEO4J + ["--set", "neo4j.external.uri=graph.example.com:7687"], "neo4j.external.uri"),
            (KAFKA + ["--set", "kafka.external.saslMechanism=none", "--set", "hardened=true"], "kafka.external.saslMechanism"),
            # Images that cannot do it: a release up to 1.3.0 whatever it claims, or a build that does not claim it.
            (QDRANT + ["--set", "image.tag=v1.2.0"], "external-store-tls"),
            (QDRANT + ["--set", "image.capabilities=auto"], "external-store-tls"),
            (NEO4J + ["--set", "neo4j.external.tls.enabled=true"], "external-store-tls"),
            (REDIS + ["--set", "redis.auth.enabled=false"], "redis.auth.enabled"),
            (REDIS + ["--set", "redis.auth.password=x"], "redis.auth.password"),
            (["--set", "redis.mode=cluster", "--set", "celery.brokerUrl=redis://c:6379/0",
              "--set", "extraEnv[0].name=REDIS_DB", "--set-string", "extraEnv[0].value=2"], "REDIS_DB"),
            (["--set", "redis.mode=cluster", "--set", "celery.brokerUrl=redis://c:6379/0",
              "--set", "extraEnv[0].name=VECTOR_DB_TYPE", "--set", "extraEnv[0].value=redis"], "VECTOR_REDIS_MODE"),
            (["--set", "mongodb.external.enabled=true"], "mongodb.enabled=false"),
        ]
        for args, named in cases:
            result = helm(*args)
            self.assertNotEqual(result.returncode, 0, named)
            self.assertIn(named, result.stderr)


# `helm template` cannot look anything up: answer the chart's live reads from values instead.
LIVE = {
    "pipeshub-ai.live.mongodbClaim": '{{- if .Values.probeClaim }}{{ .Values.probeClaim | toJson }}{{- else }}{}{{- end }}',
    "pipeshub-ai.live.kafkaStatefulSet": '{{- if .Values.probeKafka }}{"metadata":{"name":"k"}}{{- else }}{}{{- end }}',
}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class SwitchingAnExistingReleaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dir = tempfile.TemporaryDirectory()
        cls.chart = Path(cls.dir.name) / "pipeshub-ai"
        shutil.copytree(SCRATCH, cls.chart)
        for name, body in LIVE.items():
            found = 0
            for file in (cls.chart / "templates").glob("_*.tpl"):
                text, n = re.subn(r'(\{\{- define "%s" -\}\}\n).*?(\n\{\{- end -\}\})' % re.escape(name),
                                  lambda m: m.group(1) + body + m.group(2), file.read_text(), flags=re.S)
                file.write_text(text)
                found += n
            assert found == 1, name

    @classmethod
    def tearDownClass(cls) -> None:
        cls.dir.cleanup()

    def upgrade(self, *args: str) -> subprocess.CompletedProcess[str]:
        return helm("--is-upgrade", "--set", "mongodb.auth.replicaSetKey=k", *args, chart=self.chart)

    def test_standalone_mongodb_claim_is_never_deleted(self) -> None:
        owned = ["--set", "probeClaim.metadata.annotations.meta\\.helm\\.sh/release-name=ci"]
        result = self.upgrade(*MONGO, *owned)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("helm.sh/resource-policy=keep", result.stderr)
        kept = self.upgrade(*MONGO, *owned, "--set", "probeClaim.metadata.annotations.helm\\.sh/resource-policy=keep")
        self.assertEqual(kept.returncode, 0, kept.stderr)

    def test_bundled_kafka_to_external_is_refused(self) -> None:
        result = self.upgrade(*KAFKA, "--set", "probeKafka=true")
        self.assertIn("queued events would be left behind", result.stderr)

    def test_bundled_volumes_are_claim_templates(self) -> None:
        """What turning a bundled store off removes: its workload, never a PersistentVolumeClaim object holding data."""
        docs = [d for d in yaml.safe_load_all(helm().stdout) if d]
        claims = {d["metadata"]["name"] for d in docs if d["kind"] == "PersistentVolumeClaim"}
        # The app's own claim stays with any store; the standalone MongoDB one is guarded above.
        self.assertEqual(claims - {"ci-pipeshub-ai", "ci-mongodb"}, set())


if __name__ == "__main__":
    unittest.main()
