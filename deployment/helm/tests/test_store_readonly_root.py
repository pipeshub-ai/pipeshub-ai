"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

A read-only root filesystem for the data stores the chart runs (storeSecurity.readOnlyRootFilesystem):

- RO-1: on the compatibility profile the store pods are the chart's earlier ones: no readOnlyRootFilesystem and no
  volume of this feature, so `helm upgrade` of a release that leaves `hardened` unset restarts no store.
- RO-2: with hardened=true every container of Neo4j, Qdrant, ArangoDB, etcd and the chart-owned MongoDB and Redis
  runs with a read-only root, and every path the store writes outside its image is a writable emptyDir or its data
  volume: Neo4j's conf, plugins, run and /tmp (its conf seeded from the image into /conf, which the entrypoint copies
  from on every start); Qdrant's snapshots and /tmp, with its start marker moved into /tmp; ArangoDB's /tmp and Foxx
  apps; MongoDB's /tmp and /data/configdb; Redis and etcd only their data volumes.
- RO-3: storeSecurity.readOnlyRootFilesystem wins over `hardened` in both directions, and a store's own
  securityContext.readOnlyRootFilesystem wins over both, for that store only.
- RO-4: the Bitnami MongoDB (data, arbiter, hidden) and Redis subcharts run read-only on both profiles, with /tmp an
  emptyDir.
- RO-5: where the chart has store TLS (storeTls), the certificate mounts stay beside the writable ones on a read-only
  root, and no pod repeats a volume name or a container mount path, or a key of its manifest (one `volumes` list).
- RO-6: Neo4j on a read-only root refuses to render when it would start as root (its entrypoint changes ownership in the
  image); the compatibility profile and the store's own opt-out still allow root.
- RO-7: a store securityContext set to null renders as null on the compatibility profile, as before this feature, so
  the pod template does not change; on hardened=true, Qdrant's container keeps the restricted defaults under any key
  the operator sets (readOnlyRootFilesystem=false opts out of the read-only root only), and an explicit value wins.
- RO-8: a hardened Qdrant that runs as root (runAsUser 0 in its pod or container securityContext) gets runAsNonRoot
  false on its containers: the hardened pod default (true) would otherwise still apply, and Kubernetes would refuse to
  start it; the other restricted settings stay.
- RO-9: Qdrant's start marker (QDRANT_INIT_FILE_PATH) is one env entry: the operator's qdrant.env value when set, else
  the chart's on a read-only root; on a read-only root the operator's must be under a writable mount, or the render
  fails.

The checks render the chart (skipped when helm is not on PATH).
"""

from __future__ import annotations

import shutil
import subprocess
import unittest
from typing import Any

import yaml

from test_node_logging import CHART
from test_operator_settings import BASE

COMMON = ["--set", "persistence.accessModes={ReadWriteMany}", "--set", "sandbox.dind.enabled=true"]
CHART_STORES = [
    "--set", "mongodb.enabled=false", "--set", "mongodb.builtin.enabled=true",
    "--set", "redis.enabled=false", "--set", "redis.builtin.enabled=true",
    "--set", "arango.enabled=true", "--set", "arango.auth.rootPassword=ci",
    "--set", "etcd.enabled=true", "--set", "qdrant.replicaCount=2",
]
HARDENED = ["--set", "hardened=true"]

# Per workload, per container: the paths it must be able to write with a read-only root.
WRITABLE: dict[str, dict[str, list[str]]] = {
    "ci-pipeshub-ai-neo4j": {
        "neo4j-conf": ["/conf"],
        "neo4j": ["/data", "/logs", "/var/lib/neo4j/conf", "/var/lib/neo4j/plugins", "/var/lib/neo4j/run", "/tmp"],
    },
    "ci-pipeshub-ai-qdrant": {
        "qdrant-storage-guard": ["/qdrant/storage", "/tmp"],
        "qdrant": ["/qdrant/storage", "/qdrant/snapshots", "/tmp"],
    },
    "ci-pipeshub-ai-arango": {"arango": ["/var/lib/arangodb3", "/tmp", "/var/lib/arangodb3-apps"]},
    "ci-pipeshub-ai-etcd": {"etcd": ["/etcd-data"]},
    "ci-mongodb": {"keyfile": ["/keyfile"], "mongodb": ["/data/db", "/keyfile", "/tmp", "/data/configdb"]},
    "ci-redis-master": {"redis": ["/data"]},
    "ci-redis-replicas": {"redis": ["/data"]},
}
SCRATCH = {"conf-seed", "conf", "plugins", "run", "tmp", "snapshots", "apps", "configdb"}


class UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a repeated mapping key, which plain YAML loading resolves silently to the last one."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys = [self.construct_object(k, deep=deep) for k, _ in node.value]
        repeated = sorted({str(k) for k in keys if keys.count(k) > 1})
        if repeated:
            raise yaml.constructor.ConstructorError(None, None, f"repeated key {repeated}", node.start_mark)
        return super().construct_mapping(node, deep)


def helm(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", "template", "ci", str(CHART), *BASE, *COMMON, *args],
                          capture_output=True, text=True, timeout=120)


def render(*args: str) -> list[dict[str, Any]]:
    done = helm(*args)
    if done.returncode:
        raise AssertionError(done.stderr)
    return [d for d in yaml.load_all(done.stdout, Loader=UniqueKeyLoader) if d]


def workloads(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {d["metadata"]["name"]: d for d in docs if d["kind"] in {"Deployment", "StatefulSet"}}


def pod(doc: dict[str, Any]) -> dict[str, Any]:
    return doc["spec"]["template"]["spec"]


def containers(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    spec = pod(doc)
    return {c["name"]: c for c in [*(spec.get("initContainers") or []), *spec["containers"]]}


def read_only(container: dict[str, Any]) -> bool:
    return bool((container.get("securityContext") or {}).get("readOnlyRootFilesystem"))


def writable_source(doc: dict[str, Any], container: dict[str, Any], path: str) -> str:
    """What backs `path` in the container, writably: "emptyDir", "pvc", or "" when nothing does."""
    mounts = [m for m in container.get("volumeMounts", []) if m["mountPath"] == path and not m.get("readOnly")]
    if not mounts:
        return ""
    name = mounts[0]["name"]
    claims = {t["metadata"]["name"] for t in doc["spec"].get("volumeClaimTemplates", [])}
    if name in claims:
        return "pvc"
    volume = {v["name"]: v for v in pod(doc).get("volumes", [])}.get(name, {})
    if "emptyDir" in volume:
        return "emptyDir"
    if "persistentVolumeClaim" in volume:
        return "pvc"
    return ""


def env(container: dict[str, Any]) -> dict[str, Any]:
    return {e["name"]: e.get("value") for e in container.get("env", [])}


@unittest.skipUnless(shutil.which("helm"), "helm not on PATH")
class StoreReadOnlyRootTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.compat = workloads(render(*CHART_STORES))
        cls.hardened = workloads(render(*CHART_STORES, *HARDENED))

    def assert_read_only(self, found: dict[str, dict[str, Any]], name: str, want: bool) -> None:
        for cname, container in containers(found[name]).items():
            with self.subTest(workload=name, container=cname):
                self.assertEqual(read_only(container), want)

    def assert_no_scratch(self, doc: dict[str, Any]) -> None:
        names = {v["name"] for v in pod(doc).get("volumes", [])}
        self.assertFalse(names & SCRATCH, sorted(names & SCRATCH))
        self.assertNotIn("neo4j-conf", containers(doc))

    def test_ro1_compatibility_keeps_the_store_pods(self) -> None:
        for name in WRITABLE:
            doc = self.compat[name]
            with self.subTest(workload=name):
                for cname, container in containers(doc).items():
                    self.assertNotIn("readOnlyRootFilesystem", container.get("securityContext") or {}, cname)
                self.assert_no_scratch(doc)
        self.assertNotIn("QDRANT_INIT_FILE_PATH", env(containers(self.compat["ci-pipeshub-ai-qdrant"])["qdrant"]))

    def test_ro2_hardened_stores_are_read_only_with_writable_paths(self) -> None:
        for name, by_container in WRITABLE.items():
            doc = self.hardened[name]
            found = containers(doc)
            self.assertEqual(set(found), set(by_container), name)
            for cname, paths in by_container.items():
                with self.subTest(workload=name, container=cname):
                    self.assertTrue(read_only(found[cname]))
                    for path in paths:
                        self.assertIn(writable_source(doc, found[cname], path), {"emptyDir", "pvc"}, path)

    def test_ro2_neo4j_conf_comes_from_the_image_on_every_start(self) -> None:
        found = containers(self.hardened["ci-pipeshub-ai-neo4j"])
        seed = found["neo4j-conf"]
        self.assertEqual(seed["image"], found["neo4j"]["image"])
        self.assertIn("cp /var/lib/neo4j/conf/* /conf/", " ".join(seed["command"]))
        mounts = {m["mountPath"]: m for m in found["neo4j"]["volumeMounts"]}
        self.assertTrue(mounts["/conf"].get("readOnly"))
        self.assertEqual(mounts["/conf"]["name"], seed["volumeMounts"][0]["name"])
        self.assertNotEqual(mounts["/var/lib/neo4j/conf"]["name"], mounts["/conf"]["name"])

    def test_ro2_qdrant_start_marker_is_on_a_writable_path(self) -> None:
        doc = self.hardened["ci-pipeshub-ai-qdrant"]
        qdrant = containers(doc)["qdrant"]
        marker = env(qdrant)["QDRANT_INIT_FILE_PATH"]
        self.assertEqual(marker.rsplit("/", 1)[0], "/tmp")
        self.assertEqual(writable_source(doc, qdrant, "/tmp"), "emptyDir")

    def test_ro2_restricted_contexts_are_kept(self) -> None:
        for name, cname in [("ci-mongodb", "mongodb"), ("ci-mongodb", "keyfile"), ("ci-redis-master", "redis"),
                            ("ci-pipeshub-ai-qdrant", "qdrant"), ("ci-pipeshub-ai-neo4j", "neo4j")]:
            ctx = containers(self.hardened[name])[cname]["securityContext"]
            with self.subTest(workload=name, container=cname):
                self.assertIs(ctx["allowPrivilegeEscalation"], False)
                self.assertEqual(ctx["capabilities"]["drop"], ["ALL"])

    def test_ro3_the_store_switch_wins_over_hardened(self) -> None:
        on = workloads(render(*CHART_STORES, "--set", "storeSecurity.readOnlyRootFilesystem=true"))
        off = workloads(render(*CHART_STORES, *HARDENED, "--set", "storeSecurity.readOnlyRootFilesystem=false"))
        for name, by_container in WRITABLE.items():
            self.assert_read_only(on, name, True)
            self.assert_read_only(off, name, False)
            with self.subTest(workload=name):
                self.assert_no_scratch(off[name])
                for cname, paths in by_container.items():
                    for path in paths:
                        self.assertIn(writable_source(on[name], containers(on[name])[cname], path), {"emptyDir", "pvc"})
        # Compatibility MongoDB still runs its keyfile copy as root; the read-only root is added to that context.
        keyfile = containers(on["ci-mongodb"])["keyfile"]["securityContext"]
        self.assertEqual((keyfile["runAsUser"], keyfile["readOnlyRootFilesystem"]), (0, True))

    def test_ro3_a_stores_own_value_wins_for_that_store(self) -> None:
        found = workloads(render(*CHART_STORES, *HARDENED, "--set", "neo4j.securityContext.readOnlyRootFilesystem=false",
                                 "--set", "etcd.securityContext.readOnlyRootFilesystem=false"))
        self.assert_read_only(found, "ci-pipeshub-ai-neo4j", False)
        self.assert_no_scratch(found["ci-pipeshub-ai-neo4j"])
        self.assert_read_only(found, "ci-pipeshub-ai-etcd", False)
        self.assert_read_only(found, "ci-pipeshub-ai-qdrant", True)
        mine = workloads(render(*CHART_STORES, "--set", "arango.securityContext.readOnlyRootFilesystem=true"))
        self.assert_read_only(mine, "ci-pipeshub-ai-arango", True)
        self.assertEqual(writable_source(mine["ci-pipeshub-ai-arango"],
                                         containers(mine["ci-pipeshub-ai-arango"])["arango"], "/tmp"), "emptyDir")
        self.assert_read_only(mine, "ci-pipeshub-ai-neo4j", False)

    def test_ro4_bitnami_subcharts_are_read_only_on_both_profiles(self) -> None:
        for profile in ([], HARDENED):
            found = workloads(render("--set", "mongodb.hidden.enabled=true", *profile))
            for name, cname in [("ci-mongodb", "mongodb"), ("ci-mongodb-arbiter", "mongodb-arbiter"),
                                ("ci-mongodb-hidden", "mongodb"), ("ci-redis-master", "redis"),
                                ("ci-redis-replicas", "redis")]:
                container = containers(found[name])[cname]
                with self.subTest(profile=profile, workload=name):
                    self.assertTrue(read_only(container))
                    self.assertEqual(writable_source(found[name], container, "/tmp"), "emptyDir")

    def test_ro5_no_repeated_volume_or_mount(self) -> None:
        for found in (self.compat, self.hardened):
            for name in WRITABLE:
                spec = pod(found[name])
                names = [v["name"] for v in spec.get("volumes", [])]
                with self.subTest(workload=name):
                    self.assertEqual(len(names), len(set(names)), names)
                    for cname, container in containers(found[name]).items():
                        paths = [m["mountPath"] for m in container.get("volumeMounts", [])]
                        self.assertEqual(len(paths), len(set(paths)), (cname, paths))

    def test_ro5_store_tls_mounts_stay_beside_the_writable_ones(self) -> None:
        values = yaml.safe_load((CHART / "values.yaml").read_text())
        if "storeTls" not in values:
            self.skipTest("this chart has no store TLS")
        tls = [
            "--set", "storeTls.ca.secretName=store-ca",
            "--set", "redis.builtin.tls.enabled=true", "--set", "redis.builtin.tls.certSecretName=redis-cert",
            "--set", "mongodb.builtin.tls.enabled=true", "--set", "mongodb.builtin.tls.certSecretName=mongo-cert",
            "--set", "neo4j.tls.enabled=true", "--set", "neo4j.tls.certSecretName=neo4j-cert",
            "--set", "qdrant.tls.enabled=true", "--set", "qdrant.tls.certSecretName=qdrant-cert",
        ]
        found = workloads(render(*CHART_STORES, *HARDENED, *tls))
        secrets = {"ci-pipeshub-ai-neo4j": ("neo4j", "neo4j-cert"), "ci-pipeshub-ai-qdrant": ("qdrant", "qdrant-cert"),
                   "ci-mongodb": ("keyfile", "mongo-cert"), "ci-redis-master": ("redis", "redis-cert")}
        for name, (cname, secret) in secrets.items():
            doc = found[name]
            container = containers(doc)[cname]
            volumes = {v["name"]: v for v in pod(doc)["volumes"]}
            with self.subTest(workload=name):
                self.assertTrue(read_only(container))
                cert = [m for m in container["volumeMounts"]
                        if volumes.get(m["name"], {}).get("secret", {}).get("secretName") == secret]
                self.assertTrue(cert, f"{secret} is not mounted in {cname}")
                self.assertEqual(len(pod(doc)["volumes"]), len(volumes))
                for path in WRITABLE[name][cname]:
                    self.assertIn(writable_source(doc, container, path), {"emptyDir", "pvc"}, path)


    def test_ro6_neo4j_on_a_read_only_root_does_not_start_as_root(self) -> None:
        for args in (["--set", "neo4j.securityContext.runAsUser=0"], ["--set", "neo4j.podSecurityContext.runAsUser=null"]):
            with self.subTest(args=args):
                done = helm(*CHART_STORES, *HARDENED, *args)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("would start as root", done.stderr)
        root = ["--set", "neo4j.securityContext.runAsUser=0"]
        self.assert_read_only(workloads(render(*CHART_STORES, *root)), "ci-pipeshub-ai-neo4j", False)
        own = ["--set", "neo4j.securityContext.readOnlyRootFilesystem=false"]
        self.assert_read_only(workloads(render(*CHART_STORES, *HARDENED, *root, *own)), "ci-pipeshub-ai-neo4j", False)


    def test_ro7_a_null_store_security_context_stays_null(self) -> None:
        nulls = [arg for store in ("neo4j", "etcd", "arango") for arg in ("--set", f"{store}.securityContext=null")]
        found = workloads(render(*CHART_STORES, *nulls))
        for name, cname in [("ci-pipeshub-ai-neo4j", "neo4j"), ("ci-pipeshub-ai-etcd", "etcd"),
                            ("ci-pipeshub-ai-arango", "arango")]:
            container = containers(found[name])[cname]
            with self.subTest(workload=name):
                self.assertIn("securityContext", container)
                self.assertIsNone(container["securityContext"])

    def test_ro7_qdrant_root_opt_out_keeps_the_restricted_container(self) -> None:
        found = workloads(render(*CHART_STORES, *HARDENED, "--set", "qdrant.securityContext.readOnlyRootFilesystem=false"))
        doc = found["ci-pipeshub-ai-qdrant"]
        self.assert_read_only(found, "ci-pipeshub-ai-qdrant", False)
        self.assert_no_scratch(doc)
        for cname, container in containers(doc).items():
            ctx = container["securityContext"]
            with self.subTest(container=cname):
                self.assertIs(ctx["allowPrivilegeEscalation"], False)
                self.assertIs(ctx["runAsNonRoot"], True)
                self.assertEqual(ctx["capabilities"]["drop"], ["ALL"])
        mine = workloads(render(*CHART_STORES, *HARDENED, "--set", "qdrant.securityContext.allowPrivilegeEscalation=true"))
        ctx = containers(mine["ci-pipeshub-ai-qdrant"])["qdrant"]["securityContext"]
        self.assertIs(ctx["allowPrivilegeEscalation"], True)
        self.assertEqual(ctx["capabilities"]["drop"], ["ALL"])
        compat = workloads(render(*CHART_STORES, "--set", "qdrant.securityContext.runAsUser=1000"))
        self.assertEqual(containers(compat["ci-pipeshub-ai-qdrant"])["qdrant"]["securityContext"], {"runAsUser": 1000})

    def test_ro8_a_hardened_qdrant_run_as_root_can_start(self) -> None:
        """What kubelet checks is the effective value: a container key, else the pod's. uid 0 with runAsNonRoot true from
        either level never starts, and a container uid does not lift the pod's runAsNonRoot."""
        cases = {
            "pod": ["--set", "qdrant.podSecurityContext.runAsUser=0", "--set", "qdrant.podSecurityContext.runAsGroup=0",
                    "--set", "qdrant.securityContext.readOnlyRootFilesystem=false"],
            "container": ["--set", "qdrant.securityContext.runAsUser=0"],
        }
        for case, args in cases.items():
            doc = workloads(render(*CHART_STORES, *HARDENED, *args))["ci-pipeshub-ai-qdrant"]
            pod_ctx = pod(doc).get("securityContext") or {}
            for cname, container in containers(doc).items():
                ctx = container["securityContext"]
                with self.subTest(case=case, container=cname):
                    self.assertEqual(ctx.get("runAsUser", pod_ctx.get("runAsUser")), 0)
                    self.assertIsNot(ctx.get("runAsNonRoot", pod_ctx.get("runAsNonRoot")), True)
                    self.assertIs(ctx["allowPrivilegeEscalation"], False)
                    self.assertEqual(ctx["capabilities"]["drop"], ["ALL"])
        explicit = workloads(render(*CHART_STORES, *HARDENED, "--set", "qdrant.securityContext.runAsUser=0",
                                    "--set", "qdrant.securityContext.runAsNonRoot=true"))
        self.assertIs(containers(explicit["ci-pipeshub-ai-qdrant"])["qdrant"]["securityContext"]["runAsNonRoot"], True)

    def test_ro9_qdrant_start_marker_is_one_entry(self) -> None:
        mine = "/qdrant/storage/.qdrant-initialized"
        for profile in ([], HARDENED):
            found = workloads(render(*CHART_STORES, *profile, "--set", f"qdrant.env.QDRANT_INIT_FILE_PATH={mine}"))
            qdrant = containers(found["ci-pipeshub-ai-qdrant"])["qdrant"]
            names = [e["name"] for e in qdrant["env"] if e["name"] == "QDRANT_INIT_FILE_PATH"]
            with self.subTest(profile=profile):
                self.assertEqual(names, ["QDRANT_INIT_FILE_PATH"])
                self.assertEqual(env(qdrant)["QDRANT_INIT_FILE_PATH"], mine)
        for path in ("/qdrant/.qdrant-initialized", ".qdrant-initialized", "/tmpfoo/x"):
            with self.subTest(path=path):
                done = helm(*CHART_STORES, *HARDENED, "--set", f"qdrant.env.QDRANT_INIT_FILE_PATH={path}")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("QDRANT_INIT_FILE_PATH", done.stderr)
        compat = workloads(render(*CHART_STORES, "--set", "qdrant.env.QDRANT_INIT_FILE_PATH=/qdrant/.marker"))
        self.assertEqual(env(containers(compat["ci-pipeshub-ai-qdrant"])["qdrant"])["QDRANT_INIT_FILE_PATH"], "/qdrant/.marker")


if __name__ == "__main__":
    unittest.main()
