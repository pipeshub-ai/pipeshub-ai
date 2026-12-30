"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

Stores the operator runs (mongodb/neo4j/qdrant/kafka .external, redis.external): no bundled
resources for them, the app and jobs get their address, passwords come only from Secrets, and what cannot work is
refused. The checks render the chart (skipped when helm is not on PATH).
"""

from __future__ import annotations

import base64
import json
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
         "image.capabilities=sandbox-broker\\,secret-key-file\\,agent-harness\\,external-store-tls\\,kafka-env-config"]
CA = ["--set", "storeTls.ca.secretName=ca"]
MONGO = ["--set", "mongodb.enabled=false", "--set", "mongodb.external.enabled=true", "--set", "mongodb.external.existingSecret=my-mongo"]
NEO4J = ["--set", "neo4j.enabled=false", "--set", "neo4j.external.enabled=true", "--set", "neo4j.external.existingSecret=my-neo",
         "--set", "neo4j.external.uri=neo4j+s://graph.example.com:7687"]
QDRANT = ["--set", "qdrant.external.enabled=true", "--set", "qdrant.external.existingSecret=my-qdrant",
          "--set", "qdrant.external.host=vectors.example.com", *NEWER]
KAFKA = ["--set", "messageBroker.type=kafka", "--set", "kafka.external.enabled=true",
         "--set", "kafka.external.brokers=k1.example.com:9096", "--set", "kafka.external.existingSecret=my-kafka", *NEWER]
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

    def test_verification_stays_on_and_brokers_and_ipv6_hosts_render(self) -> None:
        got = env(pods(render(*NEO4J, *NEWER, *CA, "--set", "neo4j.external.tls.enabled=true",
                              "--set", "neo4j.external.uri=bolt://graph.example.com:7687"))["ci-pipeshub-ai"])
        self.assertEqual(got["NEO4J_TLS_REJECT_UNAUTHORIZED"]["value"], "true")
        for args in (KAFKA + ["--set", "kafka.external.brokers=k1:9096\\, k2:9096"],
                     REDIS + ["--set", "redis.external.host=fd00::1"]):
            self.assertEqual(helm(*args).returncode, 0, args[-1])

    def test_notes_and_readme_say_what_cannot_be_checked(self) -> None:
        # helm template prints no NOTES and `install --dry-run` asks a cluster on Helm 3: render NOTES as a field.
        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "chart"
            shutil.copytree(SCRATCH, chart)
            text = (chart / "templates" / "NOTES.txt").read_text(encoding="utf-8")
            (chart / "templates" / "NOTES.txt").unlink()
            (chart / "templates" / "_zz_notes.tpl").write_text('{{- define "zz.notes" -}}\n' + text + "\n{{- end }}\n", encoding="utf-8")
            (chart / "templates" / "zz-notes.yaml").write_text('notes: {{ include "zz.notes" . | toJson }}\n', encoding="utf-8")
            done = helm(*MONGO, *NEO4J, *QDRANT, *REDIS, "--show-only", "templates/zz-notes.yaml", chart=chart)
        self.assertEqual(done.returncode, 0, done.stderr)
        notes = yaml.safe_load(done.stdout)["notes"]
        self.assertIn("cannot check that the data", notes)
        self.assertNotIn("Default passwords are in use", notes)
        self.assertIn("App Secret", notes)
        self.assertIn("cannot check that the data was moved", " ".join((CHART / "README.md").read_text(encoding="utf-8").split()))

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
            (NEO4J + ["--set", "neo4j.external.uri=bolt://neo4j:pw@graph.example.com:7687"], "neo4j.external.existingSecret"),
            (NEO4J + ["--set", "neo4j.external.uri=neo4j+ssc://graph.example.com:7687"], "neo4j.external.uri"),
            (REDIS + ["--set", "redis.external.host=rediss://r.example.com:6379"], "redis.external.host"),
            (REDIS + ["--set", "redis.external.host=r.example.com:6379"], "redis.external.host"),
            (KAFKA + ["--set", "kafka.external.brokers=SASL_SSL://k.example.com:9096"], "kafka.external.brokers"),
            (KAFKA + ["--set", "kafka.external.brokers=k1:9096\\,k2"], "kafka.external.brokers"),
            (["--set", "mongodb.external.existingSecret=s"], "mongodb.external.enabled"),
            (["--set", "neo4j.external.existingSecret=s"], "neo4j.external.enabled"),
            (["--set", "qdrant.external.existingSecret=s"], "qdrant.external.enabled"),
            (["--set", "kafka.external.existingSecret=s"], "kafka.external.enabled"),
            (KAFKA + ["--set", "kafka.external.brokers=k1:9096\\,[fd00::1]:9096"], "DNS name"),
            (["--set", "redis.external.existingSecret=s"], "redis.external.enabled"),
            (KAFKA + ["--set", "kafka.external.saslMechanism=none", "--set", "hardened=true"], "kafka.external.saslMechanism"),
            # Images that cannot do it: a release up to 1.3.0 whatever it claims, or a build that does not claim it.
            (QDRANT + ["--set", "image.tag=v1.2.0"], "external-store-tls"),
            (NEO4J + ["--set", "neo4j.external.uri=neo4j://g.example.com:7687", "--set", "image.tag=1.3.0"], "external-store-tls"),
            (QDRANT + ["--set", "image.capabilities=auto", "--set", "image.tag=slim"], "external-store-tls"),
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
    "pipeshub-ai.live.objects": ('{{- if .root.Values.probeForbidList -}}{{- fail "cannot list workloads" -}}{{- end -}}{{- $kind := .kind -}}{{- if has $kind (.root.Values.probeForbidKinds | default list) -}}{{- fail (printf "cannot list %s" $kind) -}}{{- end -}}{{- $items := list -}}{{- range .root.Values.probeWorkloads | default list -}}'
                                 '{{- if eq .kind $kind -}}{{- $items = append $items . -}}{{- end -}}{{- end -}}'
                                 '{{- dict "items" $items | toJson -}}'),
    "pipeshub-ai.live.rootCA": '{{- if .Values.probeCluster }}{"kind":"ConfigMap"}{{- else }}{}{{- end }}',
    "pipeshub-ai.live.appDeployment": '{{- .Values.probeApp | default dict | toJson -}}',
    "pipeshub-ai.live.secret": '{{- index (.root.Values.probeSecrets | default dict) .name | default dict | toJson -}}',
    "pipeshub-ai.live.configMap": '{{- index (.root.Values.probeConfigMaps | default dict) .name | default dict | toJson -}}',
    "pipeshub-ai.live.mongodbClaim": ('{{- if and .root.Values.probeClaim (eq (dig "metadata" "name" (include "pipeshub-ai.mongodbName" .root) '
                                      '.root.Values.probeClaim) .name) }}{{ .root.Values.probeClaim | toJson }}{{- else }}{}{{- end }}'),
    # A probeClaim without labels or a name of its own is the standalone MongoDB subchart's.
    "pipeshub-ai.live.claims": ('{{- if has "PersistentVolumeClaim" (.Values.probeForbidKinds | default list) -}}{{- fail "cannot list claims" -}}{{- end -}}{{- $items := .Values.probeClaims | default list -}}{{- with .Values.probeClaim -}}'
                                '{{- $subchart := dict "metadata" (dict "name" (include "pipeshub-ai.mongodbName" $) "labels" (dict "helm.sh/chart" "mongodb-18.1.10")) -}}'
                                '{{- $items = append $items (mergeOverwrite $subchart (deepCopy .)) -}}{{- end -}}{{- dict "items" $items | toJson -}}'),
    "pipeshub-ai.live.kafkaStatefulSet": '{{- if .Values.probeKafka }}{"metadata":{"name":"k"}}{{- else }}{}{{- end }}',
}


class SwitchingBase(unittest.TestCase):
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

@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class SwitchingAnExistingReleaseTest(SwitchingBase):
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


def workload(kind: str, name: str, labels: dict[str, str], templates: tuple[str, ...] = (), claim: str = "") -> dict:
    volumes = [{"name": "d", "persistentVolumeClaim": {"claimName": claim}}] if claim else []
    return {"kind": kind, "metadata": {"name": name, "labels": {"app.kubernetes.io/instance": "ci", **labels}},
            "spec": {"replicas": 1, "volumeClaimTemplates": [{"metadata": {"name": t}} for t in templates],
                     "template": {"spec": {"volumes": volumes}}}}


def part(component: str) -> dict[str, str]:
    return {"app.kubernetes.io/name": "pipeshub-ai", "app.kubernetes.io/component": component}


ARANGO_ON = ("--set", "neo4j.enabled=false", "--set", "arango.enabled=true", "--set", "arango.auth.rootPassword=x")
# (the values that move the store out, the confirmation, the bundled component, what renders it, the claim that stays)
MOVES = {
    "MongoDB": (MONGO, "mongodb.external.dataMoved", "mongodb", (), "datadir-ci-mongodb-0"),
    "Redis": (REDIS, "redis.external.dataMoved", "master", (), "data-ci-redis-master-0"),
    "Neo4j": (NEO4J, "neo4j.external.dataMoved", "neo4j", (), "data-ci-pipeshub-ai-neo4j-0"),
    "ArangoDB": (NEO4J, "neo4j.external.dataMoved", "arango", ARANGO_ON, "ci-pipeshub-ai-arango"),
    "Qdrant": (QDRANT, "qdrant.external.dataMoved", "qdrant", (), "storage-ci-pipeshub-ai-qdrant-0"),
}


def bundled_store(store: str) -> dict:
    """The live workload of a bundled store, as the chart itself renders it, so its labels are never made up here."""
    _, _, component, args, _ = MOVES[store]
    return next(d for d in render(*args) if d["kind"] in ("StatefulSet", "Deployment")
                and d["metadata"]["labels"].get("app.kubernetes.io/component") == component)


def released(kind: str, name: str, chart: str, app: str, component: str, **more) -> dict:
    return workload(kind, name, {"helm.sh/chart": chart, "app.kubernetes.io/name": app,
                                 "app.kubernetes.io/component": component}, **more)


# The store workloads and labels `helm template` of the v1.3.0 tag renders.
RELEASE_1_3_0 = {
    "MongoDB": released("StatefulSet", "ci-mongodb", "mongodb-18.1.10", "mongodb", "mongodb", templates=("datadir",)),
    "Redis": released("StatefulSet", "ci-redis-master", "redis-24.0.0", "redis", "master", templates=("redis-data",)),
    "Neo4j": released("StatefulSet", "ci-pipeshub-ai-neo4j", "pipeshub-ai-0.2.1", "pipeshub-ai", "neo4j", templates=("data",)),
    "ArangoDB": released("Deployment", "ci-pipeshub-ai-arango", "pipeshub-ai-0.2.1", "pipeshub-ai", "arango",
                         claim="ci-pipeshub-ai-arango"),
    "Qdrant": released("StatefulSet", "ci-pipeshub-ai-qdrant", "pipeshub-ai-0.2.1", "pipeshub-ai", "qdrant",
                       templates=("storage",)),
}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class MovingAStoreOutTest(SwitchingBase):
    def test_a_running_bundled_store_is_not_left_behind_unconfirmed(self) -> None:
        for store, (values, confirm, _, _, claim) in MOVES.items():
            with self.subTest(store=store):
                live = ["--set-json", "probeWorkloads=" + json.dumps([bundled_store(store)])]
                refused = self.upgrade(*values, *live)
                self.assertNotEqual(refused.returncode, 0)
                if store in ("MongoDB", "ArangoDB"):
                    self.assertIn("With Helm 3", refused.stderr)
                for named in (store, claim, confirm, "helm rollback"):
                    self.assertIn(named, refused.stderr)
                confirmed = self.upgrade(*values, *live, "--set", f"{confirm}=true")
                self.assertEqual(confirmed.returncode, 0, confirmed.stderr)

    def test_nothing_running_needs_no_confirmation(self) -> None:
        for values, *_ in MOVES.values():
            other = workload("StatefulSet", "other-redis-master", part("redis"))
            other["metadata"]["labels"]["app.kubernetes.io/instance"] = "other"
            result = self.upgrade(*values, "--set-json", "probeWorkloads=" + json.dumps([other]))
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_release_from_1_3_0_is_recognised(self) -> None:
        for store, running in RELEASE_1_3_0.items():
            with self.subTest(store=store):
                refused = self.upgrade(*MOVES[store][0], "--set-json", "probeWorkloads=" + json.dumps([running]))
                self.assertIn(f"moves {store} away", refused.stderr)

    def test_the_workloads_the_chart_renders_are_recognised(self) -> None:
        bundled = {
            "subchart": [],
            "standalone": ["--set", "mongodb.architecture=standalone"],
            "builtin": ["--set", "mongodb.enabled=false", "--set", "mongodb.builtin.enabled=true",
                        "--set", "redis.enabled=false", "--set", "redis.builtin.enabled=true"],
            "arango": ["--set", "neo4j.enabled=false", "--set", "arango.enabled=true", "--set", "arango.auth.rootPassword=x"],
        }
        for mode, args in bundled.items():
            running = [d for d in render(*args) if d["kind"] in ("StatefulSet", "Deployment")]
            stores = ["MongoDB", "Redis", "Qdrant", "ArangoDB" if mode == "arango" else "Neo4j"]
            for store in stores:
                with self.subTest(mode=mode, store=store):
                    values, confirm, *_ = MOVES[store]
                    live = ["--set-json", "probeWorkloads=" + json.dumps(running)]
                    refused = self.upgrade(*values, *live)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn(f"moves {store} away", refused.stderr)
                    self.assertRegex(refused.stderr, r"not deleted: \S*ci-")
                    confirmed = self.upgrade(*values, *live, "--set", f"{confirm}=true")
                    self.assertEqual(confirmed.returncode, 0, confirmed.stderr)

    def test_a_missing_private_ca_is_refused_and_a_password_is_never_printed(self) -> None:
        result = helm(*MONGO, *CA, "--set", "probeCluster=true", "--set-json",
                      "probeSecrets=" + json.dumps({"my-mongo": {"data": {"mongodb-uri": "eA=="}}}), chart=self.chart)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("storeTls.ca", result.stderr)
        for args in (NEO4J + ["--set", "neo4j.external.uri=bolt://neo4j:hunter2@graph.example.com:7687"],
                     REDIS + ["--set", "redis.external.host=user:hunter2@r.example.com"],
                     KAFKA + ["--set", "kafka.external.brokers=user:hunter2@k.example.com:9096"],
                     QDRANT + ["--set", "qdrant.external.host=hunter2@q.example.com"]):
            refused = helm(*args, chart=self.chart)
            self.assertNotEqual(refused.returncode, 0, args[-1])
            self.assertNotIn("hunter2", refused.stderr + refused.stdout)

    def test_a_missing_secret_or_key_is_refused_where_the_cluster_can_be_read(self) -> None:
        cases = [(MONGO, "my-mongo", ["mongodb-uri"]), (REDIS, "my-redis", ["redis-password"]),
                 (NEO4J, "my-neo", ["neo4j-password"]), (QDRANT, "my-qdrant", ["qdrant-api-key"]),
                 (KAFKA, "my-kafka", ["username", "password"])]
        for values, name, keys in cases:
            full = {name: {"data": {k: "eA==" for k in keys}}}
            for held in ({}, {name: {"data": {"other": "eA=="}}}, {name: {"data": {keys[0]: "eA=="}}} if len(keys) > 1 else {}):
                with self.subTest(secret=name, held=held):
                    result = helm(*values, "--set", "probeCluster=true", "--set-json", "probeSecrets=" + json.dumps(held),
                                  chart=self.chart)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(name, result.stderr)
                    self.assertIn(keys[-1], result.stderr)
            there = helm(*values, "--set", "probeCluster=true", "--set-json", "probeSecrets=" + json.dumps(full), chart=self.chart)
            self.assertEqual(there.returncode, 0, there.stderr)
            unreadable = helm(*values, chart=self.chart)
            self.assertEqual(unreadable.returncode, 0, unreadable.stderr)


BUNDLED = {"mongodb": MONGO, "redis": REDIS, "neo4j": NEO4J, "qdrant": QDRANT}


def app_on(*stores: str) -> list[str]:
    annotations = {"pipeshub.ai/external-stores": ",".join(stores)}
    return ["--set-json", "probeApp=" + json.dumps({"metadata": {"name": "ci-pipeshub-ai", "annotations": annotations}})]


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class MovingBackTest(SwitchingBase):
    def test_the_release_records_which_stores_are_outside(self) -> None:
        def recorded(*args: str) -> str | None:
            app = next(d for d in render(*args) if d["kind"] == "Deployment" and d["metadata"]["name"] == "ci-pipeshub-ai")
            return app["metadata"].get("annotations", {}).get("pipeshub.ai/external-stores")

        self.assertEqual(recorded(*MONGO, *NEO4J, *QDRANT, *REDIS), "mongodb,redis,neo4j,qdrant")
        self.assertIsNone(recorded())

    def test_going_back_to_the_bundled_store_needs_its_own_confirmation(self) -> None:
        for store in BUNDLED:
            with self.subTest(store=store):
                refused = self.upgrade(*app_on(store))
                self.assertNotEqual(refused.returncode, 0)
                for named in (f"{store}.external.dataMovedBack", "helm rollback"):
                    self.assertIn(named, refused.stderr)
                for args in (["--set", f"{store}.external.dataMovedBack=true"], []):
                    accepted = self.upgrade(*(args or app_on()), *(app_on(store) if args else []))
                    self.assertEqual(accepted.returncode, 0, accepted.stderr)
                install = helm(*app_on(store), chart=self.chart)
                self.assertEqual(install.returncode, 0, install.stderr)

    def test_a_confirmation_kept_from_an_earlier_switch_is_refused(self) -> None:
        for store, values in BUNDLED.items():
            for args, flag in ((["--set", f"{store}.external.dataMoved=true"], "dataMoved"),
                               (values + ["--set", f"{store}.external.dataMovedBack=true"], "dataMovedBack")):
                with self.subTest(store=store, flag=flag):
                    refused = helm(*args, chart=self.chart)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn(f"{store}.external.{flag}=true", refused.stderr)
        self.assertNotIn("dataMoved", yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))["kafka"]["external"])


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class RefusalConditionsTest(SwitchingBase):
    def test_every_claim_of_a_scaled_store_is_named_and_an_install_asks_nothing(self) -> None:
        values, running = MOVES["Redis"][0], bundled_store("Redis")
        for replicas, claim in ((2, "data-ci-redis-master-1"), (0, "data-ci-redis-master-0")):
            scaled = json.loads(json.dumps(running))
            scaled["spec"]["replicas"] = replicas
            refused = self.upgrade(*values, "--set-json", "probeWorkloads=" + json.dumps([scaled]))
            self.assertIn(claim, refused.stderr)
        install = helm(*values, "--set-json", "probeWorkloads=" + json.dumps([running]), chart=self.chart)
        self.assertEqual(install.returncode, 0, install.stderr)

    def test_a_uri_pasted_into_a_name_is_refused_and_not_printed(self) -> None:
        uri = "mongodb://root:hunter2@db.example.com/es"
        for args in (MONGO + ["--set", "mongodb.external.existingSecret=" + uri], MONGO + ["--set", "mongodb.external.uriKey=" + uri],
                     NEO4J + ["--set", "neo4j.external.passwordKey=" + uri], KAFKA + ["--set", "kafka.external.usernameKey=" + uri],
                     REDIS + ["--set", "redis.external.existingSecret=" + uri],
                     QDRANT + ["--set", "qdrant.external.host=q.example.com?api-key=hunter2"]):
            with self.subTest(args=args[-1]):
                refused = helm(*args, "--set", "probeCluster=true", chart=self.chart)
                self.assertNotEqual(refused.returncode, 0)
                self.assertNotIn("hunter2", refused.stderr + refused.stdout)

    def test_a_password_in_a_cluster_endpoint_or_a_uri_query_is_refused(self) -> None:
        # No probeCluster: the missing-Secret refusal must not be what stops these.
        cluster = [*REDIS, "--set", "redis.external.host=", "--set", "redis.mode=cluster",
                   "--set", "celery.brokerUrl=redis://other:6379/0", "--set"]
        ok = helm(*cluster, "redis.external.clusterEndpoints=c.example.com:6379", chart=self.chart)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        for args, value in ((cluster + ["redis.external.clusterEndpoints=u:hunter2@c.example.com:6379"], "clusterEndpoints"),
                            (NEO4J + ["--set", "neo4j.external.uri=bolt://g.example.com?password=hunter2"], "neo4j.external.uri"),
                            (NEO4J + ["--set", "neo4j.external.uri=neo4j://g.example.com?region=eu&Token=hunter2"],
                             "neo4j.external.uri")):
            with self.subTest(args=args[-1]):
                refused = helm(*args, chart=self.chart)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(value, refused.stderr)
                self.assertNotIn("hunter2", refused.stderr + refused.stdout)
        routing = helm(*NEO4J, "--set", "neo4j.external.uri=neo4j://g.example.com:7687?region=eu", *NEWER, chart=self.chart)
        self.assertEqual(routing.returncode, 0, routing.stderr)

    def test_a_number_for_a_secret_name_gets_a_plain_answer(self) -> None:
        result = helm(*MONGO, "--set", "mongodb.external.existingSecret=123", "--set", "probeCluster=true", chart=self.chart)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Secret 123 with key(s) mongodb-uri", result.stderr)

    def test_an_empty_key_is_as_good_as_none(self) -> None:
        held = {"my-mongo": {"data": {"mongodb-uri": ""}}}
        refused = helm(*MONGO, "--set", "probeCluster=true", "--set-json", "probeSecrets=" + json.dumps(held), chart=self.chart)
        self.assertNotEqual(refused.returncode, 0)

    ESO = ["--set", "secretManagement.externalSecrets.enabled=true", "--set", "probeCluster=true",
           "--set", "secretManagement.externalSecrets.secretStoreRef.name=s",
           "--set", "secretManagement.externalSecrets.remoteRefs.secretKey=prod/secret-key"]
    OWN = "ci-pipeshub-ai-secrets"

    def test_the_secret_external_secrets_is_about_to_create_is_not_expected_yet(self) -> None:
        args = [*REDIS, *self.ESO, "--set", "secretManagement.externalSecrets.remoteRefs.redisPassword=prod/redis"]
        own = helm(*args, "--set", f"redis.external.existingSecret={self.OWN}", chart=self.chart)
        self.assertEqual(own.returncode, 0, own.stderr)
        other = helm(*args, chart=self.chart)
        self.assertIn("named for redis.external", other.stderr)

    def test_that_external_secret_must_make_every_key_a_store_needs(self) -> None:
        for args, store, key in ((REDIS, "redis", "redis-password"), (MONGO, "mongodb", "mongodb-uri"),
                                 (QDRANT, "qdrant", "qdrant-api-key"), (NEO4J, "neo4j", "neo4j-password")):
            with self.subTest(store=store):
                named = [*args, *self.ESO, "--set", f"{store}.external.existingSecret={self.OWN}"]
                missing = helm(*named, chart=self.chart)
                self.assertNotEqual(missing.returncode, 0)
                self.assertIn(f"has no key {key}", missing.stderr)
                made = helm(*named, "--set", f"secretManagement.externalSecrets.extraRemoteRefs.{key}=prod/x", chart=self.chart)
                self.assertEqual(made.returncode, 0, made.stderr)

    def test_a_renamed_mongodb_claim_is_found(self) -> None:
        owned = ["--set", "probeClaim.metadata.annotations.meta\\.helm\\.sh/release-name=ci"]
        for setting, name in (("mongodb.nameOverride=docs", "ci-docs"), ("mongodb.fullnameOverride=olddb", "olddb")):
            with self.subTest(setting=setting):
                claims = [d["metadata"]["name"] for d in render("--set", setting, "--set", "mongodb.architecture=standalone")
                          if d["kind"] == "PersistentVolumeClaim" and d["metadata"]["name"] != "ci-pipeshub-ai"]
                self.assertEqual(claims, [name])  # what the subchart itself names it
                refused = self.upgrade(*MONGO, *owned, "--set", setting, "--set", f"probeClaim.metadata.name={name}")
                self.assertIn(f"annotate pvc {name} helm.sh/resource-policy=keep", refused.stderr)
        text = (CHART / "templates" / "_external.tpl").read_text(encoding="utf-8")
        self.assertIn('lookup "v1" "PersistentVolumeClaim" .root.Release.Namespace .name', text)

    def test_a_claim_the_running_workload_mounts_is_kept_whatever_the_values_name(self) -> None:
        # The override that named it may be gone from this upgrade's values.
        running = [{"kind": "Deployment", "metadata": {"name": "olddb", "labels": {
            "app.kubernetes.io/instance": "ci", "app.kubernetes.io/component": "mongodb", "app.kubernetes.io/name": "mongodb"}},
            "spec": {"template": {"spec": {"volumes": [{"name": "datadir", "persistentVolumeClaim": {"claimName": "olddb"}}]}}}}]
        claim = ["--set-json", "probeWorkloads=" + json.dumps(running), "--set", "probeClaim.metadata.name=olddb",
                 "--set", "probeClaim.metadata.annotations.meta\\.helm\\.sh/release-name=ci"]
        moved = self.upgrade(*MONGO, "--set", "mongodb.external.dataMoved=true", *claim)
        self.assertNotEqual(moved.returncode, 0)
        self.assertIn("annotate pvc olddb helm.sh/resource-policy=keep", moved.stderr)
        switch = self.upgrade("--set", "mongodb.architecture=replicaset", *claim)
        self.assertIn("PVC olddb holds data from a standalone MongoDB", switch.stderr)

    def test_broker_addresses_are_rendered_without_spaces(self) -> None:
        got = env(pods(render(*KAFKA, "--set", "kafka.external.brokers= k1:9096 \\, k2:9096 "))["ci-pipeshub-ai"])
        self.assertEqual(got["KAFKA_BROKERS"]["value"], "k1:9096,k2:9096")

    def test_the_readme_redis_row_works_on_a_preset_that_runs_its_own(self) -> None:
        readme = (CHART / "README.md").read_text(encoding="utf-8")
        row = next(line for line in readme.splitlines() if line.startswith("| Redis |"))
        self.assertIn("redis.builtin.enabled=false", row)

    def test_the_kafka_settings_the_app_stored_are_not_left_behind(self) -> None:
        def running(broker: str) -> str:
            return "probeApp=" + json.dumps({"spec": {"template": {"spec": {"containers": [
                {"env": [{"name": "MESSAGE_BROKER", "value": broker}]}]}}}})
        refused = self.upgrade(*KAFKA, "--set-json", running("redis"))
        self.assertIn("on a release that runs on", refused.stderr)
        self.assertIn("helm uninstall", refused.stderr)
        self.assertIn("install anew on empty stores", refused.stderr)
        self.assertEqual(self.upgrade(*KAFKA, "--set-json", running("kafka")).returncode, 0)
        self.assertIn("install anew on empty stores", self.upgrade(*KAFKA, "--set", "probeKafka=true").stderr)

        def entries(*env: dict) -> str:
            return "probeApp=" + json.dumps({"spec": {"template": {"spec": {"containers": [
                {"env": [{"name": "MESSAGE_BROKER", **e} for e in env]}]}}}})
        # Kubernetes takes the last entry of a name: an earlier one is not read.
        stale = self.upgrade(*KAFKA, "--set-json", entries({"value": "redis"}, {"value": "kafka"}))
        self.assertEqual(stale.returncode, 0, stale.stderr)
        for last in ({"value": "redis"}, {"valueFrom": {"configMapKeyRef": {"name": "c", "key": "k"}}}):
            with self.subTest(last=last):
                refused = self.upgrade(*KAFKA, "--set-json", entries({"value": "kafka"}, last))
                self.assertNotEqual(refused.returncode, 0)
                self.assertNotIn("<nil>", refused.stderr)
        app = next(d for d in render(*KAFKA) if d["kind"] == "Deployment" and d["metadata"]["name"] == "ci-pipeshub-ai")
        self.assertIn("kafka", app["metadata"]["annotations"]["pipeshub.ai/external-stores"].split(","))
        recorded = 'probeApp={"metadata":{"annotations":{"pipeshub.ai/external-stores":"kafka"}}}'
        for broker in ("redis", "kafka"):
            with self.subTest(broker=broker):
                off = self.upgrade("--set", f"messageBroker.type={broker}", "--set-json", recorded)
                self.assertNotEqual(off.returncode, 0)
                self.assertIn("turn kafka.external off", off.stderr)
                self.assertIn("install anew on empty stores", off.stderr)

    def test_the_broker_reads_the_redis_keys_the_app_does_and_nothing_else(self) -> None:
        def broker(*args: str) -> dict:
            done = helm("--set", "config.sandboxMode=broker", "--set", "sandbox.dind.enabled=true", *args, chart=self.chart)
            self.assertEqual(done.returncode, 0, done.stderr)
            return pods([d for d in yaml.safe_load_all(done.stdout) if d])["ci-pipeshub-ai-sandbox-broker"]

        direct = [{"name": "REDIS_DB", "value": "3"}, {"name": "REDIS_KV_PREFIX", "value": "other:"},
                  {"name": "OPENAI_API_KEY", "value": "sk"}]
        got = env(broker("--set-json", "extraEnv=" + json.dumps(direct)))
        self.assertEqual((got["REDIS_DB"]["value"], got["REDIS_KV_PREFIX"]["value"]), ("3", "other:"))
        self.assertNotIn("OPENAI_API_KEY", got)

        def ref(kind: str, name: str, key: str) -> dict:
            return {kind: {"name": name, "key": key, "optional": True}}

        pod = broker("--set-json", 'extraEnvFrom=[{"secretRef":{"name":"app-secrets"}}]')
        self.assertEqual(env(pod)["REDIS_DB"]["valueFrom"], ref("secretKeyRef", "app-secrets", "REDIS_DB"))
        self.assertEqual(env(pod)["REDIS_KV_PREFIX"]["valueFrom"], ref("secretKeyRef", "app-secrets", "REDIS_KV_PREFIX"))
        self.assertEqual([list(e) for e in pod["containers"][0]["envFrom"]], [["configMapRef"]])
        prefixed = env(broker("--set-json", 'extraEnvFrom=[{"prefix":"REDIS_","configMapRef":{"name":"loc"}}]'))
        self.assertEqual(prefixed["REDIS_DB"]["valueFrom"], ref("configMapKeyRef", "loc", "DB"))
        two = ["--set", "config.sandboxMode=broker", "--set", "sandbox.dind.enabled=true",
               "--set-json", 'extraEnvFrom=[{"configMapRef":{"name":"a"}},{"secretRef":{"name":"b"}}]']
        readable = ["--set", "probeCluster=true"]

        def held(**data: dict) -> list[str]:
            return ["--set-json", "probeConfigMaps=" + json.dumps({"a": {"data": data.get("a", {"OTHER": "x"})}}),
                    "--set-json", "probeSecrets=" + json.dumps({"b": {"data": data.get("b", {"OTHER": "eA=="})}})]

        # Refusing needs evidence: unrelated sources, an unreadable cluster and a missing source are no evidence.
        for name, extra in (("neither holds it", [*readable, *held()]), ("cluster not readable", held(a={"REDIS_DB": "1"})),
                            ("sources missing", readable)):
            with self.subTest(name):
                done = helm(*two, *extra, chart=self.chart)
                self.assertEqual(done.returncode, 0, done.stderr)
                got = env(pods([d for d in yaml.safe_load_all(done.stdout) if d])["ci-pipeshub-ai-sandbox-broker"])
                self.assertNotIn("REDIS_DB", got)
                self.assertNotIn("REDIS_KV_PREFIX", got)
        for held_by, source in (({"a": {"REDIS_DB": "1"}}, "ConfigMap a"), ({"b": {"REDIS_DB": "Mg=="}}, "Secret b")):
            with self.subTest(source):
                refused = helm(*two, *readable, *held(**held_by), chart=self.chart)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(f"{source} in extraEnvFrom holds REDIS_DB", refused.stderr)
        said = [{"name": "REDIS_DB", "value": "0"}, {"name": "REDIS_KV_PREFIX", "value": "pipeshub:kv:"}]
        got = env(broker(*two[4:], *readable, *held(a={"REDIS_DB": "1"}), "--set-json", "extraEnv=" + json.dumps(said)))
        self.assertEqual((got["REDIS_DB"]["value"], got["REDIS_KV_PREFIX"]["value"]), ("0", "pipeshub:kv:"))
        self.assertIn("set REDIS_DB and REDIS_KV_PREFIX in extraEnv", self.notes(*two))
        self.assertNotIn("set REDIS_DB and REDIS_KV_PREFIX", self.notes(*two, "--set-json", "extraEnv=" + json.dumps(said)))
        # A source whose prefix cannot carry the names does not count.
        other = 'extraEnvFrom=[{"secretRef":{"name":"b"}},{"prefix":"LLM_","secretRef":{"name":"c"}}]'
        self.assertEqual(env(broker("--set-json", other))["REDIS_DB"]["valueFrom"], ref("secretKeyRef", "b", "REDIS_DB"))

    def test_a_release_after_1_3_gets_external_store_tls_from_auto(self) -> None:
        stores = [*QDRANT[:-len(NEWER)], *NEO4J, "--set", "neo4j.external.uri=bolt://graph.example.com:7687"]
        got = env(pods(render(*stores, "--set", "image.tag=1.4.0"))["ci-pipeshub-ai"])  # default image.capabilities
        self.assertEqual((got["QDRANT_TLS_ENABLED"]["value"], got["NEO4J_TLS_ENABLED"]["value"]), ("true", "true"))
        for image in (["image.tag=1.3.1"], ["image.tag=latest"], ["image.tag=1.4.0", "image.digest=sha256:" + "a" * 64]):
            with self.subTest(image=image):
                refused = helm(*stores, *[a for value in image for a in ("--set", value)])
                self.assertIn("external-store-tls", refused.stderr)
        labelled = re.search(r'LABEL ai\.pipeshub\.capabilities="([^"]+)"', (CHART.parents[2] / "Dockerfile").read_text(encoding="utf-8"))
        self.assertIn("external-store-tls", labelled[1].split(","))

    def test_extra_env_is_read_as_the_app_renders_it(self) -> None:
        entries = [{"name": "REDIS_KV_PREFIX", "value": "{{ .Release.Name }}:"}, {"name": "{{ .Values.probeName }}", "value": "3"}]
        docs = render("--set", "config.sandboxMode=broker", "--set", "sandbox.dind.enabled=true",
                      "--set", "probeName=REDIS_DB", "--set-json", "extraEnv=" + json.dumps(entries))
        app, broker = (pods(docs)[name]["containers"][0]["env"] for name in ("ci-pipeshub-ai", "ci-pipeshub-ai-sandbox-broker"))
        for name, value in (("REDIS_KV_PREFIX", "ci:"), ("REDIS_DB", "3")):
            with self.subTest(name=name):
                for env_list in (app, broker):
                    self.assertEqual([e["value"] for e in env_list if e["name"] == name][-1], value)
        # The same list decides the chart's own checks on it.
        refused = helm("--set", "redis.mode=cluster", "--set", "celery.brokerUrl=redis://c:6379/0",
                       "--set", "probeName=REDIS_DB", "--set-json", "extraEnv=" + json.dumps(entries[1:]))
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("extraEnv sets REDIS_DB", refused.stderr)

    def test_tls_to_an_external_store_is_on_unless_turned_off(self) -> None:
        plain = ["--set", "neo4j.external.uri=bolt://graph.example.com:7687"]
        got = env(pods(render(*QDRANT, *NEO4J, *plain, *NEWER))["ci-pipeshub-ai"])
        self.assertEqual((got["QDRANT_TLS_ENABLED"]["value"], got["NEO4J_TLS_ENABLED"]["value"]), ("true", "true"))
        off = ["--set", "qdrant.external.tls.enabled=false", "--set", "neo4j.external.tls.enabled=false"]
        old = ["--set", "image.tag=1.3.0"]
        got = env(pods(render(*QDRANT, *NEO4J, *plain, *off, *old))["ci-pipeshub-ai"])
        self.assertNotIn("QDRANT_TLS_ENABLED", got)
        self.assertNotIn("NEO4J_TLS_ENABLED", got)
        for args, setting in ((QDRANT, "qdrant.external.tls.enabled=false"),
                              (NEO4J + plain, "neo4j.external.tls.enabled=false")):
            refused = helm(*args, *old)
            self.assertNotEqual(refused.returncode, 0, setting)
            self.assertIn(setting, refused.stderr)
        self.assertNotIn("NEO4J_TLS_ENABLED", env(pods(render(*NEO4J))["ci-pipeshub-ai"]))  # neo4j+s brings its own

    def notes(self, *args: str) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "chart"
            shutil.copytree(self.chart, chart)
            text = (chart / "templates" / "NOTES.txt").read_text(encoding="utf-8")
            (chart / "templates" / "NOTES.txt").unlink()
            (chart / "templates" / "_zz_notes.tpl").write_text('{{- define "zz.notes" -}}\n' + text + "\n{{- end }}\n", encoding="utf-8")
            (chart / "templates" / "zz-notes.yaml").write_text('notes: {{ include "zz.notes" . | toJson }}\n', encoding="utf-8")
            done = helm(*args, "--show-only", "templates/zz-notes.yaml", chart=chart)
        self.assertEqual(done.returncode, 0, done.stderr)
        return " ".join(yaml.safe_load(done.stdout)["notes"].split())

    def test_notes_say_when_a_password_crosses_unencrypted(self) -> None:
        warned = "crosses the network unencrypted"
        self.assertIn(f"External Redis: its password {warned}", self.notes(*REDIS))
        self.assertNotIn(warned, self.notes(*REDIS, "--set", "redis.clientTls.enabled=true"))
        off = self.notes(*QDRANT, *NEO4J, "--set", "qdrant.external.tls.enabled=false",
                         "--set", "neo4j.external.tls.enabled=false", "--set", "neo4j.external.uri=bolt://g.example.com:7687")
        self.assertIn(f"External Qdrant: its API key {warned}", off)
        self.assertIn(f"External Neo4j: its password {warned}", off)
        self.assertNotIn(warned, self.notes(*QDRANT, *NEO4J))

        def mongo(uri: str) -> str:
            held = {"my-mongo": {"data": {"mongodb-uri": base64.b64encode(uri.encode()).decode()}}}
            return self.notes(*MONGO, "--set", "probeCluster=true", "--set-json", "probeSecrets=" + json.dumps(held))

        for uri, encrypted in (("mongodb://u:hunter2@db:27017/", False), ("mongodb+srv://u:hunter2@db/?tls=false", False),
                               ("mongodb+srv://u:hunter2@db/", True), ("mongodb://u:hunter2@db/?replicaSet=r&TLS=true", True),
                               ("mongodb://u:hunter2@db/?ssl=true", True), ("mongodb://u:hunter2@db/?tls=true\n", True)):
            with self.subTest(uri=uri):
                text = mongo(uri)
                self.assertEqual(f"External MongoDB: its password {warned}" in text, not encrypted)
                self.assertNotIn("hunter2", text)
        # Without cluster access the URI cannot be read.
        self.assertIn("External MongoDB: the chart cannot read its URI here", self.notes(*MONGO))

    def test_a_redis_variable_the_broker_cannot_resolve_is_refused(self) -> None:
        broker = ["--set", "config.sandboxMode=broker", "--set", "sandbox.dind.enabled=true"]
        for name in ("REDIS_DB", "REDIS_KV_PREFIX"):
            with self.subTest(name=name):
                refused = helm(*broker, "--set-json", "extraEnv=" + json.dumps([{"name": name, "value": "$(MINE)"}]))
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(f"extraEnv sets {name} with a $(...) reference", refused.stderr)
        escaped = helm(*broker, "--set-json", "extraEnv=" + json.dumps([{"name": "REDIS_KV_PREFIX", "value": "a$$(b):"}]))
        self.assertEqual(escaped.returncode, 0, escaped.stderr)
        prefix = render(*broker, "--set-json", 'extraEnvFrom=[{"prefix":"REDIS_DB","secretRef":{"name":"s"}}]')
        got = env(pods(prefix)["ci-pipeshub-ai-sandbox-broker"])
        self.assertNotIn("REDIS_DB", got)

    def test_tls_stays_on_when_the_tls_block_is_missing(self) -> None:
        got = env(pods(render(*QDRANT, *NEO4J, "--set", "neo4j.external.uri=bolt://g.example.com:7687", *NEWER,
                              "--set", "qdrant.external.tls=null", "--set", "neo4j.external.tls=null"))["ci-pipeshub-ai"])
        self.assertEqual((got["QDRANT_TLS_ENABLED"]["value"], got["NEO4J_TLS_ENABLED"]["value"]), ("true", "true"))

    def test_the_claim_follows_the_release_name_rule_and_guards_the_replica_set_switch(self) -> None:
        claims = subprocess.run(["helm", "template", "my-mongodb", str(SCRATCH), *SECRETS, "--set", "mongodb.architecture=standalone"],
                                capture_output=True, text=True, timeout=120, check=True).stdout
        names = [d["metadata"]["name"] for d in yaml.safe_load_all(claims) if d and d["kind"] == "PersistentVolumeClaim"]
        self.assertIn("my-mongodb", names)
        refused = subprocess.run(["helm", "template", "my-mongodb", str(self.chart), "--is-upgrade", *SECRETS,
                                  "--set", "mongodb.auth.replicaSetKey=k", *MONGO, "--set", "probeClaim.metadata.name=my-mongodb",
                                  "--set", "probeClaim.metadata.annotations.meta\\.helm\\.sh/release-name=my-mongodb"],
                                 capture_output=True, text=True, timeout=120, check=False)
        self.assertIn("annotate pvc my-mongodb helm.sh/resource-policy=keep", refused.stderr)
        switch = self.upgrade("--set", "mongodb.architecture=replicaset", "--set", "mongodb.nameOverride=docs",
                              "--set", "probeClaim.metadata.name=ci-docs")
        self.assertIn("PVC ci-docs holds data from a standalone MongoDB", switch.stderr)

    def test_a_first_install_lists_no_workloads(self) -> None:
        for args in ([], MONGO, [*NEO4J], [*QDRANT], KAFKA, REDIS):
            with self.subTest(args=args[-1:] or "defaults"):
                done = helm(*args, "--set", "probeForbidList=true", chart=self.chart)
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_claim_the_release_does_not_own_is_not_said_to_be_deleted(self) -> None:
        switch = ["--set", "mongodb.architecture=replicaset", "--set", "probeClaim.metadata.name=ci-mongodb"]
        owned = self.upgrade(*switch, "--set", "probeClaim.metadata.annotations.meta\\.helm\\.sh/release-name=ci")
        self.assertIn("would make Helm delete it", owned.stderr)
        mine = [{"kind": "Deployment", "metadata": {"name": "ci-mongodb", "labels": {
            "app.kubernetes.io/instance": "ci", "app.kubernetes.io/component": "mongodb"}},
            "spec": {"template": {"spec": {"volumes": [{"name": "datadir", "persistentVolumeClaim": {"claimName": "mine"}}]}}}}]
        kept = self.upgrade("--set", "mongodb.architecture=replicaset", "--set", "mongodb.persistence.existingClaim=mine",
                            "--set-json", "probeWorkloads=" + json.dumps(mine), "--set", "probeClaim.metadata.name=mine")
        self.assertIn("PVC mine holds data from a standalone MongoDB", kept.stderr)
        self.assertNotIn("delete", kept.stderr)

    def test_another_releases_mongodb_is_not_this_ones(self) -> None:
        theirs = [{"kind": "Deployment", "metadata": {"name": "other-mongodb", "labels": {
            "app.kubernetes.io/instance": "other", "app.kubernetes.io/component": "mongodb"}},
            "spec": {"template": {"spec": {"volumes": [{"name": "datadir", "persistentVolumeClaim": {"claimName": "other-mongodb"}}]}}}}]
        done = self.upgrade("--set", "mongodb.architecture=replicaset", "--set-json", "probeWorkloads=" + json.dumps(theirs),
                            "--set", "probeClaim.metadata.name=other-mongodb")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_broker_note_counts_only_sources_that_can_hold_the_names(self) -> None:
        broker = ["--set", "config.sandboxMode=broker", "--set", "sandbox.dind.enabled=true"]
        one = 'extraEnvFrom=[{"secretRef":{"name":"a"}},{"prefix":"LLM_","secretRef":{"name":"b"}}]'
        self.assertNotIn("set REDIS_DB and REDIS_KV_PREFIX", self.notes(*broker, "--set-json", one))
        two = 'extraEnvFrom=[{"secretRef":{"name":"a"}},{"prefix":"REDIS_","secretRef":{"name":"b"}}]'
        self.assertIn("set REDIS_DB and REDIS_KV_PREFIX", self.notes(*broker, "--set-json", two))

    def test_notes_say_when_kafka_sends_a_password_in_the_clear(self) -> None:
        said = "External Kafka: its password crosses the network unencrypted"
        plain = ["--set", "kafka.external.saslMechanism=plain"]
        self.assertIn(said, self.notes(*KAFKA, *plain, "--set", "kafka.external.ssl=false"))
        for args in (plain, ["--set", "kafka.external.ssl=false"]):  # TLS on; or SCRAM, which sends no password
            self.assertNotIn(said, self.notes(*KAFKA, *args))

    def test_only_a_standalone_data_volume_is_a_standalone_claim(self) -> None:
        def running(kind: str, volume: str, claim: str) -> list[str]:
            labels = {"app.kubernetes.io/instance": "ci", "app.kubernetes.io/component": "mongodb"}
            workload = {"kind": kind, "metadata": {"name": "ci-mongodb", "labels": labels}, "spec": {"template": {"spec": {
                "volumes": [{"name": volume, "persistentVolumeClaim": {"claimName": claim}}]}}}}
            return ["--set-json", "probeWorkloads=" + json.dumps([workload]), "--set", f"probeClaim.metadata.name={claim}"]

        replica_set = ["--set", "mongodb.architecture=replicaset"]
        for kind, volume in (("StatefulSet", "datadir"), ("StatefulSet", "backup"), ("Deployment", "backup")):
            with self.subTest(kind=kind, volume=volume):
                done = self.upgrade(*replica_set, *running(kind, volume, "extra"))
                self.assertEqual(done.returncode, 0, done.stderr)
        renamed = self.upgrade(*replica_set, "--set", "mongodb.persistence.name=db", *running("Deployment", "db", "old"))
        self.assertIn("PVC old holds data", renamed.stderr)

    def test_a_note_says_what_extra_env_makes_of_store_tls(self) -> None:
        for args, name, said in ((QDRANT, "QDRANT_TLS_ENABLED", "External Qdrant: its API key"),
                                 ([*NEO4J, "--set", "neo4j.external.uri=bolt://graph:7687"], "NEO4J_TLS_ENABLED", "External Neo4j: its password")):
            off = [*args, "--set", f"{name.split('_')[0].lower()}.external.tls.enabled=false"]

            def extra(entry: dict) -> list[str]:
                return ["--set-json", "extraEnv=" + json.dumps([{"name": name, **entry}])]

            with self.subTest(name):
                self.assertIn(said, self.notes(*off))
                self.assertIn(said, self.notes(*off, *extra({"value": "false"})))
                self.assertNotIn(said, self.notes(*off, *extra({"value": "true"})))
                unread = self.notes(*off, *extra({"valueFrom": {"configMapKeyRef": {"name": "c", "key": "k"}}}))
                self.assertIn(f"{name} in extraEnv or extraEnvFrom, which the chart cannot read", unread)

    def test_the_offline_mongodb_note_names_the_tls_override(self) -> None:
        self.assertIn("without tls=false or ssl=false", self.notes(*MONGO))

    def test_a_new_fullname_does_not_hide_what_the_release_runs(self) -> None:
        def workload(component: str, annotations: dict, env: list) -> str:
            return "probeWorkloads=" + json.dumps([{"kind": "StatefulSet" if component == "kafka" else "Deployment",
                "metadata": {"name": f"old-{component}", "annotations": annotations,
                "labels": {"app.kubernetes.io/instance": "ci", "app.kubernetes.io/component": component}},
                "spec": {"template": {"spec": {"containers": [{"env": env}]}}}}])

        on_redis = workload("main", {}, [{"name": "MESSAGE_BROKER", "value": "redis"}])
        self.assertIn("on a release that runs on", self.upgrade(*KAFKA, "--set-json", on_redis).stderr)
        self.assertIn("runs the chart's Kafka", self.upgrade(*KAFKA, "--set-json", workload("kafka", {}, [])).stderr)
        left = workload("main", {"pipeshub.ai/external-stores": "kafka"}, [])
        self.assertIn("turn kafka.external off", self.upgrade("--set-json", left).stderr)

    def test_external_kafka_is_read_from_the_environment_by_an_image_that_can(self) -> None:
        got = env(pods(render(*KAFKA))["ci-pipeshub-ai"])
        self.assertEqual(got["KAFKA_CONFIG_FROM_ENV"]["value"], "true")
        for image in (["image.tag=1.3.0"], ["image.tag=slim", "image.capabilities=auto"], ["image.capabilities=external-store-tls"]):
            with self.subTest(image=image):
                refused = helm(*KAFKA, *[a for value in image for a in ("--set", value)])
                self.assertNotEqual(refused.returncode, 0, "accepted")
                self.assertIn("kafka-env-config", refused.stderr)
        labelled = re.search(r'LABEL ai\.pipeshub\.capabilities="([^"]+)"', (CHART.parents[2] / "Dockerfile").read_text(encoding="utf-8"))
        self.assertIn("kafka-env-config", labelled[1].split(","))
        auto = env(pods(render(*KAFKA[:-len(NEWER)], "--set", "image.tag=1.4.0"))["ci-pipeshub-ai"])
        self.assertEqual(auto["KAFKA_CONFIG_FROM_ENV"]["value"], "true")
        bundled = env(pods(render("--set", "messageBroker.type=kafka", "--set", "kafka.enabled=true"))["ci-pipeshub-ai"])
        self.assertNotIn("KAFKA_CONFIG_FROM_ENV", bundled)

    @staticmethod
    def _bundled(component: str, chart: str = "", kind: str = "StatefulSet", policy: str = "", claim: str = "") -> list[str]:
        labels = {"app.kubernetes.io/instance": "ci", "app.kubernetes.io/component": component, "app.kubernetes.io/name": "cache"}
        if chart:
            labels["helm.sh/chart"] = chart
        spec: dict = {"template": {"spec": {"volumes": [{"name": "d", "persistentVolumeClaim": {"claimName": claim}}] if claim else []}}}
        if policy:
            spec["persistentVolumeClaimRetentionPolicy"] = {"whenDeleted": policy}
        workload = {"kind": kind, "metadata": {"name": "ci-cache", "labels": labels}, "spec": spec}
        return ["--set-json", "probeWorkloads=" + json.dumps([workload])]

    def test_a_store_is_known_by_its_subchart_whatever_it_was_named(self) -> None:
        for component in ("master", "replica"):
            with self.subTest(component):
                refused = self.upgrade(*REDIS, *self._bundled(component, "redis-24.0.0"))
                self.assertIn("moves Redis away", refused.stderr)
        daemons = self.upgrade(*REDIS, *self._bundled("master", "redis-24.0.0", "DaemonSet"))
        self.assertIn("moves Redis away", daemons.stderr)
        another = self.upgrade(*REDIS, *self._bundled("broker", "redis-cluster-11.0.0"))
        self.assertEqual(another.returncode, 0, another.stderr)

    @staticmethod
    def _claims(name: str, component: str, chart: str = "", owner: str = "ci", keep: bool = False) -> list[str]:
        labels = {"app.kubernetes.io/component": component, **({"helm.sh/chart": chart} if chart else {})}
        annotations = {"meta.helm.sh/release-name": owner, **({"helm.sh/resource-policy": "keep"} if keep else {})}
        return ["--set-json", "probeClaims=" + json.dumps([{"metadata": {"name": name, "labels": labels, "annotations": annotations}}])]

    def test_no_claim_of_a_bundled_store_is_deleted_by_turning_it_off(self) -> None:
        # Mounted by nothing: the claim itself says it is the store's.
        for store, args, component, chart in (("MongoDB", MONGO, "mongodump", "mongodb-18.1.10"),
                                              ("Redis", REDIS, "master", "redis-24.0.0"), ("Neo4j", NEO4J, "neo4j", ""),
                                              ("ArangoDB", NEO4J, "arango", ""), ("Qdrant", QDRANT, "qdrant", "")):
            moved = [*args, "--set", f"{'neo4j' if store == 'ArangoDB' else store.lower()}.external.dataMoved=true"]
            with self.subTest(store):
                refused = self.upgrade(*moved, *self._claims("data", component, chart))
                self.assertIn(f"The bundled {store} is off and its PVC data", refused.stderr)
                for safe in ({"keep": True}, {"owner": "other"}):
                    done = self.upgrade(*moved, *self._claims("data", component, chart, **safe))
                    self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_subchart_turned_off_for_the_builtin_store_keeps_its_claim_too(self) -> None:
        for name, component, chart, args in (
                ("MongoDB", "mongodb", "mongodb-18.1.10", ["mongodb.enabled=false", "mongodb.builtin.enabled=true"]),
                ("Redis", "master", "redis-24.0.0", ["redis.enabled=false", "redis.builtin.enabled=true"])):
            with self.subTest(name):
                values = [a for value in args for a in ("--set", value)]
                refused = self.upgrade(*values, *self._claims("data", component, chart))
                self.assertIn(f"The bundled {name} is off and its PVC data", refused.stderr)
        # The builtin store's own component label does not make a claim the subchart's, and a subchart that runs keeps none back.
        for args in (["--set", "mongodb.enabled=false", "--set", "mongodb.builtin.enabled=true", *self._claims("data", "mongodb")],
                     self._claims("data", "mongodb", "mongodb-18.1.10"),
                     [*REDIS, *self._claims("data", "master", "redis-cluster-11.0.0")]):
            done = self.upgrade(*args)
            self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_private_ca_that_is_missing_stops_the_switch(self) -> None:
        moved = [*REDIS, "--set", "redis.external.dataMoved=true", "--set", "probeCluster=true",
                 *self._bundled("master", "redis-24.0.0")]
        password = {"my-redis": {"data": {"redis-password": "eA=="}}}
        config = [*moved, "--set", "storeTls.ca.configMapName=my-ca"]
        for live in ({}, {"my-ca": {"data": {"other": "x"}}}):
            refused = self.upgrade(*config, "--set-json", "probeSecrets=" + json.dumps(password),
                                   "--set-json", "probeConfigMaps=" + json.dumps(live))
            self.assertIn("ConfigMap my-ca with key ca.crt", refused.stderr)
        for live in ({"data": {"ca.crt": "x"}}, {"binaryData": {"ca.crt": "eA=="}}):
            done = self.upgrade(*config, "--set-json", "probeSecrets=" + json.dumps(password),
                                "--set-json", "probeConfigMaps=" + json.dumps({"my-ca": live}))
            self.assertEqual(done.returncode, 0, done.stderr)
        # The CA in the Secret this release's ExternalSecret makes: asked for is not yet delivered.
        eso = [*moved, *self.ESO, "--set", f"storeTls.ca.secretName={self.OWN}",
               "--set", "secretManagement.externalSecrets.extraRemoteRefs.ca\\.crt=prod/ca"]
        refused = self.upgrade(*eso, "--set-json", "probeSecrets=" + json.dumps({**password, self.OWN: {"data": {}}}))
        self.assertIn("does not hold key ca.crt yet", refused.stderr)

    def test_a_vector_mode_the_chart_cannot_read_is_not_refused(self) -> None:
        cluster = [*REDIS, "--set", "redis.mode=cluster", "--set", "redis.external.clusterEndpoints=r:6379", "--set", "redis.external.host=",
                   "--set", "extraEnv[0].name=VECTOR_DB_TYPE", "--set", "extraEnv[0].value=redis"]
        self.assertIn("needs a standalone Redis", self.upgrade(*cluster).stderr)
        for unknown in (["--set", "extraEnv[1].name=VECTOR_REDIS_MODE",
                         "--set", "extraEnv[1].valueFrom.configMapKeyRef.name=c",
                         "--set", "extraEnv[1].valueFrom.configMapKeyRef.key=k"],
                        ["--set", "extraEnvFrom[0].configMapRef.name=c"]):
            with self.subTest(unknown=unknown[1]):
                done = self.upgrade(*cluster, *unknown)
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_tls_an_env_source_may_turn_on_is_not_called_off(self) -> None:
        for store, args, host in (("Neo4j", NEO4J, ["--set", "neo4j.external.uri=neo4j://n:7687"]), ("Qdrant", QDRANT, [])):
            off = [*args, *host, "--set", f"{store.lower()}.external.tls.enabled=false"]
            with self.subTest(store):
                self.assertIn(f"WARNING: External {store}", self.notes(*off))
                said = self.notes(*off, "--set", "extraEnvFrom[0].configMapRef.name=c")
                self.assertNotIn(f"WARNING: External {store}", said)
                self.assertIn(f"External {store}: whether TLS is used", said)

    def test_an_upgrade_that_moves_nothing_lists_no_claims_of_its_own(self) -> None:
        # With allowRename the rename check lists nothing, so an account may hold no right to these.
        quiet = ["--set", "allowRename=true", "--set", "probeForbidKinds={PersistentVolumeClaim,StatefulSet,DaemonSet}"]
        for args in ([], ["--set", "mongodb.architecture=standalone"],
                     ["--set", "mongodb.enabled=false", "--set", "mongodb.builtin.enabled=true",
                      "--set", "redis.enabled=false", "--set", "redis.builtin.enabled=true"]):
            with self.subTest(args=args[1::2]):
                done = self.upgrade(*args, *quiet)
                self.assertEqual(done.returncode, 0, done.stderr)
        for args in (MONGO, REDIS, NEO4J, QDRANT):
            with self.subTest(args=args[-1:]):
                self.assertIn("cannot list", self.upgrade(*args, *quiet).stderr)

    def test_a_claim_a_statefulset_still_owns_stops_the_move(self) -> None:
        # The policy is Retain already: at zero replicas Kubernetes never takes the owner off.
        def claim(kind: str, name: str) -> list[str]:
            owner = {"apiVersion": "v1", "kind": kind, "name": name, "uid": "u"}
            return ["--set-json", "probeClaims=" + json.dumps([{"metadata": {"name": "data-ci-cache-0", "ownerReferences": [owner]}}])]

        for args, component, chart, confirm in ((REDIS, "master", "redis-24.0.0", "redis"), (NEO4J, "neo4j", "", "neo4j"),
                                                (["--set", "redis.enabled=false", "--set", "redis.builtin.enabled=true"],
                                                 "master", "redis-24.0.0", "")):
            moved = [*args, *self._bundled(component, chart, policy="Retain")]
            moved += ["--set", f"{confirm}.external.dataMoved=true"] if confirm else []
            with self.subTest(component=component, builtin=not confirm):
                for owner in (("StatefulSet", "ci-cache"), ("Pod", "ci-cache-1")):
                    refused = self.upgrade(*moved, *claim(*owner))
                    self.assertIn("patch pvc data-ci-cache-0 --type=merge", refused.stderr)
                for owner in (("StatefulSet", "other"), ("Pod", "ci-cache-old-1")):
                    done = self.upgrade(*moved, *claim(*owner))
                    self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_statefulset_that_deletes_its_claims_gets_a_command_that_works(self) -> None:
        for args, component, chart in ((REDIS, "master", "redis-24.0.0"), (NEO4J, "neo4j", "")):
            with self.subTest(component):
                refused = self.upgrade(*args, "--set", f"{'redis' if chart else 'neo4j'}.external.dataMoved=true",
                                       *self._bundled(component, chart, policy="Delete"))
                self.assertIn("patch statefulset ci-cache", refused.stderr)
                # No value is named: the subcharts keep theirs under master, replica or sentinel.
                self.assertNotIn("persistentVolumeClaimRetentionPolicy.whenDeleted=", refused.stderr)

    def test_a_key_external_secrets_has_not_delivered_stops_the_switch(self) -> None:
        eso = [*self.ESO, "--set", "secretManagement.externalSecrets.remoteRefs.redisPassword=prod/bundled-redis",
               "--set", "secretManagement.externalSecrets.extraRemoteRefs.external-redis-password=prod/redis",
               "--set", "redis.external.passwordKey=external-redis-password",
               "--set", "redis.external.existingSecret=ci-pipeshub-ai-secrets", "--set", "redis.external.dataMoved=true"]
        running = self._bundled("master", "redis-24.0.0")

        def secret(**data: str) -> list[str]:
            return ["--set-json", "probeSecrets=" + json.dumps({"ci-pipeshub-ai-secrets": {"data": data}})]

        # The bundled Redis's own password is in the Secret already, under the default key name.
        own = secret(**{"redis-password": "eA=="})
        shared = self.upgrade(*REDIS, *eso, *running, *own, "--set", "redis.external.passwordKey=redis-password")
        self.assertIn("redis-password is the key the bundled store reads", shared.stderr)
        refused = self.upgrade(*REDIS, *eso, *running, *own)
        self.assertIn("does not hold key external-redis-password yet", refused.stderr)
        for args in ([*running, *secret(**{"external-redis-password": "eA=="})], own):
            done = self.upgrade(*REDIS, *eso, *args)
            self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_broker_copies_no_reference_that_reads_its_own_pod(self) -> None:
        for source in ({"fieldRef": {"fieldPath": "metadata.name"}}, {"resourceFieldRef": {"resource": "limits.cpu"}}):
            for name in ("REDIS_DB", "REDIS_KV_PREFIX"):
                with self.subTest(name=name, source=list(source)):
                    refused = helm("--set", "config.sandboxMode=broker", "--set", "sandbox.dind.enabled=true",
                                   "--set-json", "extraEnv=" + json.dumps([{"name": name, "valueFrom": source}]),
                                   chart=self.chart)
                    self.assertIn(f"extraEnv sets {name} from a fieldRef or resourceFieldRef", refused.stderr)

    def test_the_kafka_values_are_the_only_source(self) -> None:
        for name in ("KAFKA_CONFIG_FROM_ENV", "KAFKA_BROKERS", "KAFKA_SSL", "KAFKA_SASL_MECHANISM", "KAFKA_USERNAME",
                     "KAFKA_PASSWORD"):
            with self.subTest(name):
                refused = helm(*KAFKA, "--set-json", "extraEnv=" + json.dumps([{"name": name, "value": "x"}]))
                self.assertNotEqual(refused.returncode, 0, "accepted")
                self.assertIn(f"extraEnv sets {name} with kafka.external.enabled", refused.stderr)
        nobody = env(pods(render(*KAFKA, "--set", "kafka.external.saslMechanism=none"))["ci-pipeshub-ai"])
        self.assertEqual(nobody["KAFKA_USERNAME"], {"name": "KAFKA_USERNAME", "value": ""})
        self.assertNotIn("KAFKA_PASSWORD", nobody)

    def test_any_change_of_the_kafka_settings_is_taken(self) -> None:
        ran = [{"name": "MESSAGE_BROKER", "value": "kafka"}, {"name": "KAFKA_BROKERS", "value": "was:9092"},
               {"name": "KAFKA_SSL", "value": "true"}]
        app = ["--set-json", "probeApp=" + json.dumps({"spec": {"template": {"spec": {"containers": [{"env": ran}]}}}})]
        for change in (["kafka.external.ssl=false"], ["kafka.external.saslMechanism=none"], ["kafka.external.brokers=new:9096"]):
            with self.subTest(change=change):
                done = self.upgrade(*KAFKA, "--set", change[0], *app)
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_data_volume_is_the_one_the_running_mongodb_mounts(self) -> None:
        def running(volume: str, path: str, claim: str) -> list[str]:
            labels = {"app.kubernetes.io/instance": "ci", "app.kubernetes.io/component": "mongodb"}
            spec = {"volumes": [{"name": volume, "persistentVolumeClaim": {"claimName": claim}}],
                    "containers": [{"name": "mongodb", "volumeMounts": [{"name": volume, "mountPath": path}]}]}
            workload = {"kind": "Deployment", "metadata": {"name": "olddb", "labels": labels}, "spec": {"template": {"spec": spec}}}
            return ["--set-json", "probeWorkloads=" + json.dumps([workload]), "--set", f"probeClaim.metadata.name={claim}",
                    "--set", "probeClaim.metadata.annotations.meta\\.helm\\.sh/release-name=ci"]

        # fullnameOverride and persistence.name both left out of the upgrade: the live mount still says which it is.
        moved = self.upgrade(*MONGO, "--set", "mongodb.external.dataMoved=true", *running("db", "/bitnami/mongodb", "olddb"))
        self.assertIn("annotate pvc olddb helm.sh/resource-policy=keep", moved.stderr)
        other = self.upgrade("--set", "mongodb.architecture=replicaset", *running("backup", "/backup", "extra"))
        self.assertEqual(other.returncode, 0, other.stderr)

    def test_a_statefulset_that_deletes_its_claims_stops_the_move(self) -> None:
        def running(policy: str | None) -> list[str]:
            labels = {"app.kubernetes.io/instance": "ci", "app.kubernetes.io/component": "mongodb"}
            spec: dict = {"template": {"spec": {}}}
            if policy:
                spec["persistentVolumeClaimRetentionPolicy"] = {"whenDeleted": policy, "whenScaled": "Retain"}
            return ["--set-json", "probeWorkloads=" + json.dumps(
                [{"kind": "StatefulSet", "metadata": {"name": "ci-mongodb", "labels": labels}, "spec": spec}])]

        move = [*MONGO, "--set", "mongodb.external.dataMoved=true"]
        refused = self.upgrade(*move, *running("Delete"))
        self.assertIn("patch statefulset ci-mongodb", refused.stderr)
        for policy in ("Retain", None):
            with self.subTest(policy=policy):
                done = self.upgrade(*move, *running(policy))
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_no_new_right_is_needed_to_read_secrets(self) -> None:
        templates = "".join(p.read_text(encoding="utf-8") for p in (CHART / "templates").iterdir() if p.is_file())
        self.assertNotRegex(templates, r'lookup "v1" "Secret" [^ ]+ ""')


if __name__ == "__main__":
    unittest.main()
