"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

Stores the operator runs (mongodb/neo4j/qdrant/kafka .external, redis.external, postgresql.external): no bundled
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
# No release has these capabilities yet: a build that does is named by its own tag.
NEWER = ["--set", "image.tag=1.4.0", "--set",
         "image.capabilities=sandbox-broker\\,secret-key-file\\,agent-harness\\,postgres-only\\,external-store-tls"]
CA = ["--set", "storeTls.ca.secretName=ca"]
PGURL = "?sslmode=verify-full&sslrootcert=/etc/pipeshub/store-tls/ca.crt"
MONGO = ["--set", "mongodb.enabled=false", "--set", "mongodb.external.enabled=true", "--set", "mongodb.external.existingSecret=my-mongo"]
NEO4J = ["--set", "neo4j.enabled=false", "--set", "neo4j.external.enabled=true", "--set", "neo4j.external.existingSecret=my-neo",
         "--set", "neo4j.external.uri=neo4j+s://graph.example.com:7687"]
QDRANT = ["--set", "qdrant.external.enabled=true", "--set", "qdrant.external.existingSecret=my-qdrant",
          "--set", "qdrant.external.host=vectors.example.com", "--set", "qdrant.external.tls.enabled=true", *NEWER]
KAFKA = ["--set", "messageBroker.type=kafka", "--set", "kafka.external.enabled=true",
         "--set", "kafka.external.brokers=k1.example.com:9096", "--set", "kafka.external.existingSecret=my-kafka"]
REDIS = ["--set", "redis.enabled=false", "--set", "redis.external.enabled=true", "--set", "redis.external.host=cache.example.com",
         "--set", "redis.external.existingSecret=my-redis", "--set", "redis.auth.password="]
PG = ["--set", "messageBroker.type=postgres", "--set", "mongodb.enabled=false", "--set", "redis.enabled=false",
      "--set", "neo4j.enabled=false", "--set", "postgresql.external.enabled=true",
      "--set", "postgresql.external.host=db.example.com", "--set", "postgresql.external.existingSecret=my-pg",
      *CA, *NEWER, "--set", "postgresql.migrate.image.repository=reg.example.com/migrate",
      "--set", "postgresql.bootstrap.adminUsername=admin", "--set", "postgresql.bootstrap.existingSecret=my-pg-admin",
      "--set", "config.sandboxMode=off"]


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

    def test_postgres_only(self) -> None:
        docs = render(*PG, *PARSING)
        names = [d["metadata"]["name"] for d in docs]
        self.assertEqual([n for n in names if re.search("-(mongodb|redis|neo4j|qdrant|kafka|zookeeper|arango)", n)], [])
        for name in ("ci-pipeshub-ai", "ci-pipeshub-ai-parsing"):
            got = env(pods(docs)[name])
            for key in ("DOC_STORE", "DATA_STORE", "KV_STORE_TYPE", "MESSAGE_BROKER"):
                self.assertEqual(got[key]["value"], "postgres", key)
            self.assertEqual(got["VECTOR_DB_TYPE"]["value"], "pgvector")
            self.assertEqual(got["PG_POOLER"]["value"], "none")
            self.assertEqual(got["PG_NODE_URL"]["value"],
                             "postgresql://pipeshub_node_login:$(PG_NODE_PASSWORD)@db.example.com:5432/pipeshub" + PGURL)
            self.assertEqual(secret_ref(got["PG_NODE_PASSWORD"]), ("my-pg", "node-password"))
            self.assertFalse([k for k in got if k.startswith(("REDIS_HOST", "MONGO_", "QDRANT_", "NEO4J_"))])
        for worker in ("placement", "fold", "upkeep"):
            self.assertIn("db.example.com", env(pods(docs)[f"ci-pipeshub-ai-pg-{worker}"])["PG_JOBS_URL"]["value"])

    def test_migration_job_runs_before_install_and_upgrade(self) -> None:
        job = next(d for d in render(*PG) if d["kind"] == "Job" and d["metadata"]["name"] == "ci-pipeshub-ai-pg-migrate")
        self.assertEqual(job["metadata"]["annotations"]["helm.sh/hook"], "pre-install,pre-upgrade")
        self.assertIn("before-hook-creation", job["metadata"]["annotations"]["helm.sh/hook-delete-policy"])
        spec = job["spec"]["template"]["spec"]
        self.assertEqual(spec["initContainers"][0]["command"][-1], "db.bootstrap_roles")
        self.assertEqual(spec["containers"][0]["command"][-1], "db.migrate")
        # Every login db.bootstrap_roles may create has its password, or it refuses to run.
        source = (CHART.parents[2] / "backend/db/bootstrap_roles.py").read_text(encoding="utf-8")
        boot = {e["name"] for e in spec["initContainers"][0]["env"]}
        services = re.search(r"SERVICES = \(([^)]*)\)", source).group(1)
        wanted = {f"PG_{s.strip(' \"').upper()}_PASSWORD" for s in services.split(",")}
        self.assertLessEqual(wanted | {"PG_MIGRATE_PASSWORD", "PG_JOBS_PASSWORD", "PG_BACKUP_PASSWORD", "PG_ADMIN_URL"}, boot)
        # Nothing the job needs is made by the release itself.
        self.assertNotIn("serviceAccountName", spec)

    def test_tls_ca_reaches_postgres_urls_and_job(self) -> None:
        docs = render(*PG, "--set", "postgresql.external.sslMode=disable")     # not a value of this chart
        for name, pod in pods(docs).items():
            for c in [*pod.get("initContainers", []), *pod["containers"]]:
                for e in c.get("env", []):
                    if "://" in e.get("value", "") and e["value"].startswith("postgresql"):
                        self.assertTrue(e["value"].endswith(PGURL), f"{name} {e['name']} {e['value']}")
        self.assertIn("store-tls-ca", [v["name"] for v in pods(docs)["ci-pipeshub-ai-pg-migrate"]["volumes"]])

    def test_pooler(self) -> None:
        got = env(pods(render(*PG, "--set", "postgresql.external.pooler.host=pooler"))["ci-pipeshub-ai"])
        self.assertIn("@pooler:6432/", got["PG_NODE_URL"]["value"])
        self.assertIn("@db.example.com:5432/", got["PG_LISTEN_URL"]["value"])
        self.assertEqual(got["PG_POOLER"]["value"], "pgbouncer_txn")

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

    def test_an_administrator_name_with_an_at_sign_is_encoded(self) -> None:
        job = pods(render(*PG, "--set", "postgresql.bootstrap.adminUsername=adm@srv"))["ci-pipeshub-ai-pg-migrate"]
        self.assertIn("://adm%40srv:", env({"containers": job["initContainers"]})["PG_ADMIN_URL"]["value"])
        self.assertEqual(env({"containers": job["initContainers"]})["PG_BOOTSTRAP_EXTENSIONS"]["value"],
                         "vector,pg_trgm,btree_gin")

    def test_network_policies_to_postgres(self) -> None:
        names = {d["metadata"]["name"] for d in render(*PG, *PARSING, "--set", "networkPolicy.enabled=true")
                 if d["kind"] == "NetworkPolicy"}
        for component in ("main", "pg-placement", "pg-fold", "pg-upkeep", "parsing"):
            self.assertIn(f"ci-pipeshub-ai-{component}-to-postgres", names)

    def test_the_sandbox_broker_is_refused_with_postgres(self) -> None:
        result = helm(*PG, "--set", "config.sandboxMode=broker")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("broker", result.stderr)

    def test_reused_values_without_the_new_defaults(self) -> None:
        got = env(pods(render(*MONGO, *KAFKA, "--set", "mongodb.external.replicaSet=null", "--set", "kafka.external.ssl=null",
                              "--set", "kafka.external.saslMechanism=null"))["ci-pipeshub-ai"])
        self.assertEqual((got["REPLICA_SET_AVAILABLE"]["value"], got["KAFKA_SSL"]["value"],
                          got["KAFKA_SASL_MECHANISM"]["value"]), ("true", "true", "scram-sha-512"))

    def test_workers_and_job_are_placed_like_the_app(self) -> None:
        got = pods(render(*PG, "--set", "nodeSelector.pool=a", "--set", "image.pullPolicy=Always"))
        for name in ("pg-migrate", "pg-placement", "pg-fold", "pg-upkeep"):
            pod = got[f"ci-pipeshub-ai-{name}"]
            self.assertEqual(pod["nodeSelector"], {"pool": "a"}, name)
            self.assertEqual(pod["containers"][0]["imagePullPolicy"], "Always", name)

    def test_no_password_in_a_value_or_argument(self) -> None:
        for args in (MONGO + NEO4J + QDRANT + KAFKA + REDIS, PG):
            for name, pod in pods(render(*args)).items():
                for c in [*pod.get("initContainers", []), *pod["containers"]]:
                    for e in c.get("env", []):
                        value = str(e.get("value", ""))
                        if "PASSWORD" in e["name"] or "API_KEY" in e["name"] or e["name"] == "MONGO_URI":
                            self.assertEqual(value, "", f"{name} {e['name']}")
                        for password in re.findall(r"://[^/:@]*:([^@]*)@", value):
                            self.assertRegex(password, r"^\$\([A-Z_]+\)$", f"{name} {e['name']}")
        secrets = [d for d in render(*PG) if d["kind"] == "Secret" and d["metadata"]["name"] == "ci-pipeshub-ai-secrets"]
        self.assertFalse({"qdrant-api-key", "redis-password", "mongodb-password", "neo4j-password"} & set(secrets[0]["data"]))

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
            (PG + ["--set", "postgresql.external.host="], "postgresql.external.host"),
            (PG + ["--set", "postgresql.external.existingSecret="], "postgresql.external.existingSecret"),
            (PG + ["--set", "postgresql.migrate.image.repository="], "postgresql.migrate.image.repository"),
            (PG + ["--set", "storeTls.ca.secretName="], "storeTls.ca"),
            (PG + ["--set", "postgresql.external.host=db:5433"], "postgresql.external.host"),
            (PG + ["--set", "postgresql.external.pooler.host=postgres://pooler"], "postgresql.external.pooler.host"),
            (QDRANT + ["--set", "qdrant.external.host=https://q.example.com:6333"], "qdrant.external.host"),
            (NEO4J + ["--set", "neo4j.external.uri=graph.example.com:7687"], "neo4j.external.uri"),
            (KAFKA + ["--set", "kafka.external.saslMechanism=none", "--set", "hardened=true"], "kafka.external.saslMechanism"),
            # Images that cannot do it: a release up to 1.3.0 whatever it claims, or a build that does not claim it.
            (PG + ["--set", "image.tag=1.3.0-slim"], "postgres-only"),
            (PG + ["--set", "image.tag="], "postgres-only"),
            (PG + ["--set", "image.capabilities=sandbox-broker"], "postgres-only"),
            (QDRANT + ["--set", "image.tag=v1.2.0"], "external-store-tls"),
            (NEO4J + ["--set", "neo4j.external.tls.enabled=true"], "external-store-tls"),
            (REDIS + ["--set", "redis.auth.enabled=false"], "redis.auth.enabled"),
            (REDIS + ["--set", "redis.auth.password=x"], "redis.auth.password"),
            (["--set", "redis.mode=cluster", "--set", "celery.brokerUrl=redis://c:6379/0",
              "--set", "extraEnv[0].name=REDIS_DB", "--set-string", "extraEnv[0].value=2"], "REDIS_DB"),
            (["--set", "redis.mode=cluster", "--set", "celery.brokerUrl=redis://c:6379/0",
              "--set", "extraEnv[0].name=VECTOR_DB_TYPE", "--set", "extraEnv[0].value=redis"], "VECTOR_REDIS_MODE"),
            (PG + ["--set", "neo4j.enabled=true"], "neo4j.enabled"),
            (["--set", "messageBroker.type=postgres"], "postgresql.external.enabled"),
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
    "pipeshub-ai.live.pgPlacement": '{{- if .Values.probePg }}{"metadata":{"name":"p"}}{{- else }}{}{{- end }}',
    "pipeshub-ai.live.appDeployment": '{{- if .Values.probeApp }}{"spec":{"replicas":1}}{{- else }}{}{{- end }}',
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

    def test_postgres_on_an_existing_release_is_refused(self) -> None:
        result = self.upgrade(*PG, "--set", "probeApp=true")
        self.assertIn("for a new install", result.stderr)

    def test_turning_postgres_off_again_is_refused(self) -> None:
        result = self.upgrade("--set", "probePg=true")
        self.assertIn("nothing here copies the data back", result.stderr)

    def test_bundled_volumes_are_claim_templates(self) -> None:
        """What turning a bundled store off removes: its workload, never a PersistentVolumeClaim object holding data."""
        docs = [d for d in yaml.safe_load_all(helm().stdout) if d]
        claims = {d["metadata"]["name"] for d in docs if d["kind"] == "PersistentVolumeClaim"}
        # The app's own claim stays with any store; the standalone MongoDB one is guarded above.
        self.assertEqual(claims - {"ci-pipeshub-ai", "ci-mongodb"}, set())


if __name__ == "__main__":
    unittest.main()
