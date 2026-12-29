"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_secret_safety.py'

A default install reads its key, keys and files outlive `helm uninstall`, the same inputs render the same output, the
app and the bundled stores use one password, and pull secrets reach every pod. Renders the chart with helm (skipped
when helm is not on PATH); needs `helm dependency build` first.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from chart_probe import probe_chart
from test_netpol import notes
from test_node_logging import CHART, SECRETS

REPO = CHART.parents[2]
APP = "ci-pipeshub-ai"
APP_SECRET = "ci-pipeshub-ai-secrets"
DIND = ["--set", "sandbox.dind.enabled=true", "--set", "persistence.accessModes={ReadWriteMany}"]
BASE = [*SECRETS]  # the store passwords, qdrant key and secretKey, with DinD and RWX

# Everything the chart would otherwise generate.
SUPPLIED = [
    "--set", "mongodb.auth.replicaSetKey=ci-replica-key",
    "--set", "mongodb.builtin.existingKeyfileSecret=my-keyfile",
    "--set", "dockerProxyToken=ci-proxy-token",
    "--set", "dockerProxyBrokerToken=ci-broker-proxy-token",
    "--set", "sandboxBrokerComponentKey=ci-component-key",
    "--set", "kafka.auth.password=ci-kafka-password-0123456789",
    "--set", "etcd.tls.existingSecrets.server=my-etcd-server",
    "--set", "etcd.tls.existingSecrets.app=my-etcd-app",
    "--set", "etcd.tls.existingSecrets.sandboxBroker=my-etcd-broker",
]


def values(*names: str) -> list[str]:
    return [a for n in names for a in ("-f", str(CHART / n))]


PRESETS = {
    "default": [],
    "local": values("values-local.yaml"),
    "cloud": values("values-cloud.yaml"),
    "eks": values("values-eks.yaml"),
    "eks-single-az": values("values-eks.yaml", "values-eks-single-az.yaml"),
}
# Presets and the optional workloads, so that every pod the chart can template is rendered.
EVERYTHING = {
    **PRESETS,
    **{f"{name}-hardened": [*args, "--set", "hardened=true"] for name, args in PRESETS.items()},
    "kafka-etcd-arango-parsing-exporter": [
        "--set", "messageBroker.type=kafka", "--set", "etcd.enabled=true", "--set", "config.kvStoreType=etcd",
        "--set", "neo4j.enabled=false", "--set", "arango.enabled=true", "--set", "arango.auth.rootPassword=ci-arango",
        "--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log",
        "--set", "postgresExporter.enabled=true", "--set", "postgresExporter.dataSource=pg:5432/x",
        "--set", "postgresExporter.passwordSecret.name=pg", "--set", "config.sandboxMode=broker",
    ],
    "builtin-mongo": ["--set", "mongodb.enabled=false", "--set", "mongodb.builtin.enabled=true"],
}


def helm(*args: str, chart: Path = CHART) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", "template", "ci", str(chart), *args],
                          capture_output=True, text=True, timeout=120, check=False)


def docs(*args: str, chart: Path = CHART) -> list[dict[str, Any]]:
    done = helm(*args, chart=chart)
    assert done.returncode == 0, done.stderr
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def pods(rendered: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    found = {}
    for d in rendered:
        if d["kind"] in {"Deployment", "StatefulSet", "DaemonSet", "Job"}:
            found[f'{d["kind"]}/{d["metadata"]["name"]}'] = d["spec"]["template"]["spec"]
        elif d["kind"] == "CronJob":
            found[f'CronJob/{d["metadata"]["name"]}'] = d["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    return found


def named(rendered: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    (doc,) = [d for d in rendered if d["kind"] == kind and d["metadata"]["name"] == name]
    return doc


def env_of(rendered: list[dict[str, Any]], workload: str = APP) -> dict[str, Any]:
    spec = named(rendered, "Deployment", workload)["spec"]["template"]["spec"]
    (app,) = [c for c in spec["containers"] if c["name"] == "pipeshub-ai"]
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in app["env"]}


def ref(entry: dict[str, Any]) -> tuple[str, str]:
    return entry["secretKeyRef"]["name"], entry["secretKeyRef"]["key"]


needs_helm = unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")


@needs_helm
class SecretKeyDelivery(unittest.TestCase):
    """T1."""

    def delivery(self, *args: str) -> str:
        env = env_of(docs(*BASE, *args))
        self.assertNotEqual("SECRET_KEY" in env, "SECRET_KEY_FILE" in env)
        return "file" if "SECRET_KEY_FILE" in env else "variable"

    def test_released_images_get_the_variable(self) -> None:
        for tag in ("1.0.0", "1.0.0-slim", "1.1.0", "1.2.0-slim", "1.3.0", "1.3.0-slim", "v1.3.0", "1.3.9"):
            with self.subTest(tag=tag):
                self.assertEqual(self.delivery("--set", f"image.tag={tag}"), "variable")

    def test_a_moving_or_custom_tag_or_a_digest_gets_the_variable(self) -> None:
        for args in (["--set", "image.tag=slim"], ["--set", "image.tag=latest"], ["--set", "image.tag=main-abc123"],
                     ["--set", "image.digest=sha256:" + "0" * 64], values("values-local.yaml")):
            with self.subTest(args=args):
                self.assertEqual(self.delivery(*args), "variable")

    def test_an_image_that_reads_the_file_gets_the_file(self) -> None:
        # No tag: the chart's own release.
        for args in ([], ["--set", "image.tag=1.4.0"], ["--set", "image.tag=1.4.0-slim"], ["--set", "image.tag=2.0.0-rc.1"],
                     ["--set", "image.tag=main-abc123", "--set", "image.capabilities=secret-key-file"]):
            with self.subTest(args=args):
                self.assertEqual(self.delivery(*args), "file")

    def test_auto_is_one_item_of_the_list(self) -> None:
        env = env_of(docs(*BASE, "--set", "hardened=true", "--set", "image.tag=1.4.0",
                          "--set", "image.capabilities=auto\\,live-probes"))
        self.assertEqual(env["SANDBOX_MODE"], "broker")
        self.assertEqual(env["AGENT_HARNESS_WORKER_ENABLED"], "true")
        self.assertIn("SECRET_KEY_FILE", env)

    def test_a_tag_that_is_no_release_gets_the_variable(self) -> None:
        for tag in ("1.4.0-01", "2024.10.15", "2024.10.01", "01.4.0"):
            with self.subTest(tag=tag):
                self.assertEqual(self.delivery("--set-string", f"image.tag={tag}"), "variable")

    def test_a_digest_alone_says_nothing_even_when_the_chart_release_reads_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "pipeshub-ai"
            shutil.copytree(CHART, chart)
            text = (chart / "Chart.yaml").read_text(encoding="utf-8")
            (chart / "Chart.yaml").write_text(
                re.sub(r"(?m)^appVersion: .*$", 'appVersion: "1.4.0"', text), encoding="utf-8")
            self.assertIn("SECRET_KEY_FILE", env_of(docs(*BASE, chart=chart)))
            digest = docs(*BASE, "--set", "image.digest=sha256:" + "0" * 64, chart=chart)
            self.assertIn("SECRET_KEY", env_of(digest))

    def test_with_a_digest_the_tag_says_nothing_about_the_image(self) -> None:
        pinned = ["--set", "image.tag=1.4.0", "--set", "image.digest=sha256:" + "0" * 64]
        self.assertEqual(self.delivery(*pinned), "variable")
        self.assertEqual(self.delivery(*pinned, "--set", "image.capabilities=auto\\,secret-key-file"), "file")
        self.assertIn("add secret-key-file to image.capabilities", notes(*BASE, *pinned))
        self.assertNotIn("add secret-key-file", notes(*BASE, "--set", "image.tag=1.4.0"))

    def test_a_year_style_tag_is_no_release(self) -> None:
        self.assertEqual(self.delivery("--set-string", "image.tag=24.12.1"), "variable")

    def test_capabilities_given_as_a_list_are_refused(self) -> None:
        done = helm(*BASE, "--set", "image.capabilities={auto,live-probes}")
        self.assertIn("image.capabilities must be a comma-separated string", done.stderr)

    def test_auto_keeps_the_broker_and_the_harness(self) -> None:
        env = env_of(docs(*BASE, "--set", "hardened=true"))
        self.assertEqual(env["SANDBOX_MODE"], "broker")
        self.assertEqual(env["AGENT_HARNESS_WORKER_ENABLED"], "true")


@needs_helm
class UninstallAndReinstall(unittest.TestCase):
    """T3."""

    KEPT = {"helm.sh/resource-policy": "keep"}

    def test_the_key_secret_and_the_volumes_are_kept(self) -> None:
        rendered = docs(*BASE, "--set", "neo4j.enabled=false", "--set", "arango.enabled=true",
                        "--set", "arango.auth.rootPassword=ci-arango", "--set", "etcd.enabled=true")
        for kind, name in (("Secret", APP_SECRET), ("PersistentVolumeClaim", APP),
                           ("PersistentVolumeClaim", f"{APP}-arango"), ("PersistentVolumeClaim", f"{APP}-etcd")):
            with self.subTest(kind=kind, name=name):
                self.assertEqual(named(rendered, kind, name)["metadata"].get("annotations"), self.KEPT)

    def probe(self, held: dict[str, str], *args: str, upgrade: bool = False) -> subprocess.CompletedProcess[str]:
        pairs = [a for k, v in held.items() for a in ("--set-string", f"probe.secrets.{APP_SECRET}.{k}={v}")]
        upgrade_args = ["--is-upgrade", "--set", "mongodb.auth.replicaSetKey=k"] if upgrade else []
        with probe_chart() as chart:
            return helm(*BASE, *pairs, *upgrade_args, *args, chart=chart)

    def key_written(self, done: subprocess.CompletedProcess[str]) -> str:
        self.assertEqual(done.returncode, 0, done.stderr)
        return named([d for d in yaml.safe_load_all(done.stdout) if d], "Secret", APP_SECRET)["data"]["secret-key"]

    def test_an_empty_secret_key_adopts_the_kept_one(self) -> None:
        for upgrade in (False, True):
            with self.subTest(upgrade=upgrade):
                done = self.probe({"secret-key": "kept-key"}, "--set", "secretKey=", upgrade=upgrade)
                self.assertEqual(self.key_written(done), "a2VwdC1rZXk=")

    def test_with_no_key_anywhere_the_render_fails(self) -> None:
        done = self.probe({}, "--set", "secretKey=")
        self.assertIn("secretKey is required", done.stderr)

    def test_a_different_secret_key_is_refused(self) -> None:
        for upgrade in (False, True):
            with self.subTest(upgrade=upgrade):
                done = self.probe({"secret-key": "kept-key"}, upgrade=upgrade)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("holds a different secret-key", done.stderr)

    def test_a_rotation_passes(self) -> None:
        for name in ("secretKeyPrevious", "secretKeyNext"):
            with self.subTest(name=name):
                done = self.probe({"secret-key": "kept-key"}, "--set", f"{name}=kept-key", upgrade=True)
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_previous_key_that_is_not_the_held_one_is_refused(self) -> None:
        done = self.probe({"secret-key": "kept-key"}, "--set", "secretKeyPrevious=another", upgrade=True)
        self.assertIn("holds a different secret-key", done.stderr)

    def test_a_next_key_that_is_not_the_held_one_is_refused(self) -> None:
        done = self.probe({"secret-key": "kept-key"}, "--set", "secretKeyNext=another", upgrade=True)
        self.assertIn("holds a different secret-key", done.stderr)

    def test_a_key_given_as_extra_secret_data_is_checked_too(self) -> None:
        held = {"secret-key": "ci-secret-key"}
        done = self.probe(held, "--set", "extraSecretData.secret-key=another", upgrade=True)
        self.assertIn("holds a different secret-key", done.stderr)
        self.assertEqual(self.probe(held, "--set", "extraSecretData.secret-key=ci-secret-key",
                                    upgrade=True).returncode, 0)

    def test_a_reinstall_checks_the_mongodb_and_arango_passwords(self) -> None:
        for key, args in (("mongodb-password", []),
                          ("arango-password", ["--set", "arango.enabled=true",
                                               "--set", "arango.auth.rootPassword=ci-arango"])):
            with self.subTest(key=key):
                done = self.probe({"secret-key": "ci-secret-key", key: "earlier"}, *args)
                self.assertIn(f"holds a different {key}", done.stderr)

    def test_the_qdrant_checksum_follows_the_adopted_key(self) -> None:
        def checksum(done: subprocess.CompletedProcess[str]) -> str:
            self.assertEqual(done.returncode, 0, done.stderr)
            app = named([d for d in yaml.safe_load_all(done.stdout) if d], "Deployment", APP)
            return app["spec"]["template"]["metadata"]["annotations"]["checksum/qdrant-api-key"]

        adopted = self.probe({"secret-key": "ci-secret-key"}, "--set", "secretKey=")
        self.assertEqual(checksum(adopted), checksum(helm(*BASE)))

    def test_a_reinstall_refuses_another_store_password_and_an_upgrade_may_change_it(self) -> None:
        held = {"secret-key": "ci-secret-key", "neo4j-password": "earlier"}
        self.assertIn("holds a different neo4j-password", self.probe(held).stderr)
        self.assertEqual(self.probe(held, upgrade=True).returncode, 0)
        self.assertEqual(self.probe({**held, "neo4j-password": "ci-neo4j"}).returncode, 0)


@needs_helm
class SameInputsSameOutput(unittest.TestCase):
    """T2: what Argo CD, Flux and `helm template | kubectl apply` see."""

    def test_two_renders_are_identical(self) -> None:
        for name, args in EVERYTHING.items():
            with self.subTest(preset=name):
                first = helm(*BASE, *SUPPLIED, *args)
                self.assertEqual(first.returncode, 0, first.stderr)
                second = helm(*BASE, *SUPPLIED, *args)
                self.assertEqual(first.stdout.splitlines(), second.stdout.splitlines())

    def test_supplied_secrets_are_the_ones_mounted(self) -> None:
        rendered = docs(*BASE, *SUPPLIED, "--set", "mongodb.enabled=false", "--set", "mongodb.builtin.enabled=true",
                        "--set", "etcd.enabled=true", "--set", "config.kvStoreType=etcd")
        names = {d["metadata"]["name"] for d in rendered if d["kind"] == "Secret"}
        self.assertFalse([n for n in names if n.endswith("-keyfile") or "-etcd-" in n])
        mounted = {v["secret"]["secretName"] for spec in pods(rendered).values()
                   for v in spec.get("volumes", []) if "secret" in v}
        self.assertTrue({"my-keyfile", "my-etcd-server", "my-etcd-app"} <= mounted, mounted)

    def test_naming_the_charts_own_secret_is_refused(self) -> None:
        for args in (["--set", "mongodb.enabled=false", "--set", "mongodb.builtin.enabled=true",
                      "--set", "mongodb.builtin.existingKeyfileSecret=ci-mongodb-keyfile"],
                     ["--set", "etcd.enabled=true", "--set", "etcd.tls.existingSecrets.server=ci-pipeshub-ai-etcd-server-tls",
                      "--set", "etcd.tls.existingSecrets.app=a", "--set", "etcd.tls.existingSecrets.sandboxBroker=b"]):
            with self.subTest(args=args):
                self.assertIn("the upgrade would delete", helm(*BASE, *args).stderr)

    def test_secret_names_that_look_like_other_types_stay_strings(self) -> None:
        for names in (("true", "123", "null"), ("1e3", "off", "0123")):
            with self.subTest(names=names):
                args = [a for role, name in zip(("server", "app", "sandboxBroker"), names)
                        for a in ("--set-string", f"etcd.tls.existingSecrets.{role}={name}")]
                rendered = docs(*BASE, "--set", "etcd.enabled=true", "--set", "config.sandboxMode=broker",
                                "--set", "mongodb.builtin.existingKeyfileSecret=x", *args)
                mounted = {v["secret"]["secretName"] for spec in pods(rendered).values()
                           for v in spec.get("volumes", []) if v.get("name") == "etcd-tls"}
                self.assertEqual(mounted, set(names))

    def test_one_secret_for_two_roles_is_refused(self) -> None:
        done = helm(*BASE, "--set", "etcd.enabled=true", "--set", "etcd.tls.existingSecrets.server=a",
                    "--set", "etcd.tls.existingSecrets.app=a", "--set", "etcd.tls.existingSecrets.sandboxBroker=b")
        self.assertIn("a Secret of its own", done.stderr)

    def test_a_keyfile_secret_named_like_a_number_stays_a_string(self) -> None:
        rendered = docs(*BASE, "--set", "mongodb.builtin.enabled=true", "--set", "mongodb.enabled=false",
                        "--set-string", "mongodb.builtin.existingKeyfileSecret=123")
        names = [v["secret"]["secretName"] for spec in pods(rendered).values() for v in spec.get("volumes", [])
                 if "secret" in v]
        self.assertIn("123", names)

    def test_secret_names_yaml_reads_as_other_types_stay_strings(self) -> None:
        rendered = docs(*BASE, "--set", "etcd.enabled=true", "--set", "config.kvStoreType=etcd",
                        "--set", "etcd.tls.existingSecrets.server=true", "--set", "etcd.tls.existingSecrets.app=123",
                        "--set", "etcd.tls.existingSecrets.sandboxBroker=null-broker")
        mounted = [v["secret"]["secretName"] for spec in pods(rendered).values()
                   for v in spec.get("volumes", []) if "secret" in v and v["name"] == "etcd-tls"]
        self.assertIn("true", mounted)
        self.assertIn("123", mounted)
        self.assertTrue(all(isinstance(name, str) for name in mounted), mounted)

    def test_part_of_the_etcd_set_is_refused(self) -> None:
        done = helm(*BASE, "--set", "etcd.enabled=true", "--set", "etcd.tls.existingSecrets.server=a")
        self.assertIn("needs all of server, app and sandboxBroker", done.stderr)


EXTERNAL = ["--set", "secretManagement.externalSecrets.enabled=true",
            "--set", "secretManagement.externalSecrets.secretStoreRef.name=vault",
            *[a for k in ("secretKey", "mongodbUsername", "mongodbPassword", "mongodbReplicaSetKey", "redisPassword",
                          "neo4jPassword", "qdrantApiKey")
              for a in ("--set", f"secretManagement.externalSecrets.remoteRefs.{k}=remote/{k}")]]
EXISTING = ["--set", "secretManagement.existingSecrets.enabled=true",
            "--set", "secretManagement.existingSecrets.appSecretName=mysec"]
NO_PASSWORDS = [*DIND]


def store_refs(secret: str) -> list[str]:
    return ["--set", f"mongodb.auth.existingSecret={secret}", "--set", f"redis.auth.existingSecret={secret}"]


@needs_helm
class BundledStoresUseTheAppPasswords(unittest.TestCase):
    """T4."""

    def assert_one_reference(self, rendered: list[dict[str, Any]], secret: str, redis_key: str = "redis-password") -> None:
        app = env_of(rendered)
        self.assertEqual(ref(app["MONGO_PASSWORD"]), (secret, "mongodb-password"))
        self.assertEqual(ref(app["MONGO_USERNAME"]), (secret, "mongodb-username"))
        self.assertEqual(ref(app["REDIS_PASSWORD"]), (secret, redis_key))
        specs = pods(rendered)
        for name in ("StatefulSet/ci-mongodb", "StatefulSet/ci-redis-master"):
            references = set()
            for container in specs[name]["containers"]:
                for entry in container.get("env", []):
                    if "secretKeyRef" in entry.get("valueFrom", {}):
                        references.add(ref(entry["valueFrom"]))
            for volume in specs[name].get("volumes", []):
                if "secret" in volume:
                    references.add((volume["secret"]["secretName"], ""))
                for source in volume.get("projected", {}).get("sources", []):
                    references.add((source["secret"]["name"], ""))
            self.assertTrue(references, name)
            self.assertEqual({r[0] for r in references}, {secret}, name)
        self.assertFalse([d for d in rendered
                          if d["kind"] == "Secret" and d["metadata"]["name"] in {"ci-mongodb", "ci-redis"}])

    def test_both_external_modes_share_one_secret_and_key(self) -> None:
        for mode, args, secret in (
            ("existing", [*EXISTING, *store_refs("mysec")], "mysec"),
            ("external", [*EXTERNAL, *store_refs(APP_SECRET)], APP_SECRET),
            ("external-target", [*EXTERNAL, "--set", "secretManagement.externalSecrets.targetSecretName=custom",
                                 *store_refs("custom")], "custom"),
        ):
            with self.subTest(mode=mode):
                self.assert_one_reference(docs(*NO_PASSWORDS, *args), secret)

    def test_a_custom_redis_key_is_read_by_both(self) -> None:
        rendered = docs(*NO_PASSWORDS, *EXISTING, *store_refs("mysec"), "--set", "redis.auth.existingSecretPasswordKey=pw")
        self.assert_one_reference(rendered, "mysec", "pw")

    def test_the_external_secret_holds_what_mongodb_reads(self) -> None:
        for extra, expected in (([], {"mongodb-password": "remote/mongodbPassword",
                                      "mongodb-root-password": "remote/mongodbPassword",
                                      "mongodb-replica-set-key": "remote/mongodbReplicaSetKey"}),
                                (["--set", "mongodb.architecture=standalone"], {
                                    "mongodb-root-password": "remote/mongodbPassword"})):
            with self.subTest(extra=extra):
                rendered = docs(*NO_PASSWORDS, *EXTERNAL, *store_refs(APP_SECRET), *extra)
                (external,) = [d for d in rendered if d["kind"] == "ExternalSecret"]
                data = {e["secretKey"]: e["remoteRef"]["key"] for e in external["spec"]["data"]}
                self.assertEqual({k: data.get(k) for k in expected}, expected)

    def test_the_external_secret_holds_what_mongodb_reads_under_a_templated_name(self) -> None:
        name = APP_SECRET.replace("ci-", "{{ .Release.Name }}-", 1)
        self.assertNotEqual(name, APP_SECRET)
        # Not store_refs: Helm applies --set after --set-json, so its plain name would win.
        rendered = docs(*NO_PASSWORDS, *EXTERNAL, "--set", f"redis.auth.existingSecret={APP_SECRET}",
                        "--set-json", f'mongodb.auth.existingSecret="{name}"')
        (external,) = [d for d in rendered if d["kind"] == "ExternalSecret"]
        self.assertIn("mongodb-root-password", [e["secretKey"] for e in external["spec"]["data"]])

    def held(self, user: str, password: str, root: str, secret: str = "mysec") -> dict[str, str]:
        return {"mysec.mongodb-username": user, "mysec.mongodb-password": password,
                f"{secret}.mongodb-root-password": root, "mysec.redis-password": "r", f"{secret}.redis-password": "r"}

    def test_an_app_account_of_your_own_in_the_shared_secret_keeps_its_password(self) -> None:
        args = [*NO_PASSWORDS, *EXISTING, *store_refs("mysec")]
        for upgrade in ([], ["--is-upgrade", "--set", "mongodb.auth.rootPassword=root-pw"]):
            with self.subTest(upgrade=bool(upgrade)):
                done = self.live(self.held("pipeshub_app", "app-pw", "root-pw"), *args, *upgrade)
                self.assertEqual(done.returncode, 0, done.stderr)
                app = env_of([d for d in yaml.safe_load_all(done.stdout) if d])
                self.assertEqual(ref(app["MONGO_PASSWORD"]), ("mysec", "mongodb-password"))

    def test_a_root_login_with_another_root_password_is_refused_on_install_only(self) -> None:
        args = [*NO_PASSWORDS, *EXISTING, *store_refs("mysec")]
        held = self.held("root", "one", "two")
        self.assertIn("mongodb-password and mongodb-root-password differ", self.live(held, *args).stderr)
        upgrade = self.live(held, *args, "--is-upgrade", "--set", "mongodb.auth.rootPassword=two")
        self.assertEqual(upgrade.returncode, 0, upgrade.stderr)

    def test_an_app_account_of_your_own_with_the_store_in_another_secret(self) -> None:
        args = [*NO_PASSWORDS, *EXISTING, *store_refs("other")]
        done = self.live(self.held("pipeshub_app", "app-pw", "root-pw", "other"), *args)
        self.assertEqual(done.returncode, 0, done.stderr)
        done = self.live(self.held("root", "app-pw", "root-pw", "other"), *args)
        self.assertIn("the bundled MongoDB would not use it", done.stderr)

    def test_the_singular_application_user_counts_like_the_list(self) -> None:
        given = [*NO_PASSWORDS, *EXISTING, "--set", "mongodb.auth.username=app", "--set", "mongodb.auth.password=app-pw",
                 "--set", "mongodb.auth.database=es", "--set", "redis.auth.password=r",
                 "--set", "mongodb.auth.rootPassword=root-pw"]
        done = self.live({"mysec.mongodb-username": "app", "mysec.mongodb-password": "app-pw",
                          "mysec.redis-password": "r"}, *given)
        self.assertEqual(done.returncode, 0, done.stderr)
        # The same user, its password read from the Secret the subchart reads.
        shared = [*NO_PASSWORDS, *EXISTING, *store_refs("other"), "--set", "mongodb.auth.username=app",
                  "--set", "mongodb.auth.database=es"]
        held = {"mysec.mongodb-username": "app", "mysec.mongodb-password": "app-pw",
                "other.mongodb-root-password": "x", "other.mongodb-passwords": "app-pw",
                "mysec.redis-password": "r", "other.redis-password": "r"}
        done = self.live(held, *shared)
        self.assertEqual(done.returncode, 0, done.stderr)
        # Root with that user's password would not get in.
        done = self.live({**held, "mysec.mongodb-username": "root"}, *shared)
        self.assertIn("the bundled MongoDB would not use it", done.stderr)

    def test_each_application_user_is_checked_against_its_own_password(self) -> None:
        users = ["--set", "mongodb.auth.usernames={one,two}", "--set", "mongodb.auth.databases={a,b}",
                 "--set", "redis.auth.password=r", "--set", "mongodb.auth.rootPassword=root-pw"]
        app = {"mysec.redis-password": "r", "mysec.mongodb-username": "two"}
        for source, args, held in (
            ("values", [*EXISTING, "--set", "mongodb.auth.passwords={pw-one,pw-two}"], {}),
            ("store secret", [*EXISTING, *store_refs("other")],
             {"other.mongodb-passwords": r"pw-one\,pw-two", "other.mongodb-root-password": "root-pw",
              "other.redis-password": "r"}),
        ):
            with self.subTest(source=source):
                done = self.live({**app, **held, "mysec.mongodb-password": "pw-two"}, *NO_PASSWORDS, *args, *users)
                self.assertEqual(done.returncode, 0, done.stderr)
                for wrong in ("pw-one", "root-pw"):
                    done = self.live({**app, **held, "mysec.mongodb-password": wrong}, *NO_PASSWORDS, *args, *users)
                    self.assertIn("the bundled MongoDB would not use it", done.stderr, wrong)

    def test_an_application_user_in_the_shared_secret_must_hold_its_password_on_install(self) -> None:
        args = [*NO_PASSWORDS, *EXISTING, *store_refs("mysec"), "--set", "mongodb.auth.usernames={app}",
                "--set", "mongodb.auth.databases={es}"]
        held = {**self.held("app", "app-pw", "root-pw"), "mysec.mongodb-passwords": "app-pw"}
        done = self.live(held, *args)
        self.assertEqual(done.returncode, 0, done.stderr)
        done = self.live({**held, "mysec.mongodb-passwords": "another"}, *args)
        self.assertIn("mongodb-passwords", done.stderr)
        self.assertNotEqual(done.returncode, 0)

    def test_random_store_passwords_are_refused_with_the_flag_to_set(self) -> None:
        for args in (EXISTING, EXTERNAL):
            with self.subTest(args=args[1]):
                done = helm(*NO_PASSWORDS, *args)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("Set mongodb.auth.existingSecret=", done.stderr)
        done = helm(*NO_PASSWORDS, *EXISTING, "--set", "mongodb.auth.existingSecret=mysec")
        self.assertIn("Set redis.auth.existingSecret=mysec", done.stderr)

    def test_another_secret_is_refused_unless_it_holds_the_same_value(self) -> None:
        args = [*NO_PASSWORDS, *EXISTING, *store_refs("other")]
        self.assertIn("the bundled MongoDB would not use it", helm(*args).stderr)
        held = {"mysec.mongodb-password": "m", "mysec.redis-password": "r",
                "other.mongodb-root-password": "m", "other.redis-password": "r"}
        self.assertEqual(self.live(held, *args).returncode, 0)
        self.assertNotEqual(self.live({**held, "other.redis-password": "x"}, *args).returncode, 0)

    def live(self, held: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
        pairs = [a for k, v in held.items() for a in ("--set-string", f"probe.secrets.{k}={v}")]
        with probe_chart() as chart:
            return helm(*args, *pairs, chart=chart)

    def test_a_release_whose_stores_already_agree_still_upgrades(self) -> None:
        passwords = ["--set", "mongodb.auth.rootPassword=m", "--set", "redis.auth.password=r"]
        # Given to the subchart, with nothing to read (GitOps) and with a matching live Secret.
        self.assertEqual(helm(*NO_PASSWORDS, *EXISTING, *passwords).returncode, 0)
        app = {"mysec.mongodb-password": "m", "mysec.redis-password": "r"}
        self.assertEqual(self.live(app, *NO_PASSWORDS, *EXISTING, *passwords).returncode, 0)
        # The subchart's generated password was copied into the app's Secret.
        copied = {**app, "ci-mongodb.mongodb-root-password": "m", "ci-redis.redis-password": "r"}
        self.assertEqual(self.live(copied, *NO_PASSWORDS, *EXISTING).returncode, 0)
        # And one that does not match what the app reads.
        wrong = {**app, "mysec.mongodb-password": "another"}
        self.assertNotEqual(self.live(wrong, *NO_PASSWORDS, *EXISTING, *passwords).returncode, 0)

    def test_a_release_that_logs_in_as_an_application_user_still_upgrades(self) -> None:
        users = ["--set", "mongodb.auth.usernames={app}", "--set", "mongodb.auth.databases={es}",
                 "--set", "redis.auth.password=r", "--set", "mongodb.auth.rootPassword=root-pw"]
        given = [*NO_PASSWORDS, *EXISTING, *users, "--set", "mongodb.auth.passwords={app-pw}"]
        app = {"mysec.mongodb-username": "app", "mysec.mongodb-password": "app-pw", "mysec.redis-password": "r"}
        self.assertEqual(helm(*given).returncode, 0, helm(*given).stderr)
        self.assertEqual(self.live(app, *given).returncode, 0)
        self.assertNotEqual(self.live({**app, "mysec.mongodb-password": "other"}, *given).returncode, 0)

    def test_store_secret_names_are_resolved_as_the_subcharts_resolve_them(self) -> None:
        existing = ["--set", "secretManagement.existingSecrets.enabled=true",
                    "--set", "secretManagement.existingSecrets.appSecretName=ci-logins"]
        templated = [a for store in ("mongodb", "redis")
                     for a in ("--set-json", f'{store}.auth.existingSecret="{{{{ .Release.Name }}}}-logins"')]
        rendered = docs(*NO_PASSWORDS, *existing, *templated, "--set", "redis.auth.existingSecretPasswordKey=pw")
        self.assert_one_reference(rendered, "ci-logins", "pw")

    def test_a_single_application_user_keeps_its_password_key_and_counts_in_the_check(self) -> None:
        user = ["--set", "mongodb.auth.username=app", "--set", "mongodb.auth.database=es"]
        shared = docs(*NO_PASSWORDS, *EXISTING, *store_refs("mysec"), *user)
        self.assertEqual(ref(env_of(shared)["MONGO_PASSWORD"]), ("mysec", "mongodb-password"))
        given = [*NO_PASSWORDS, *EXISTING, *user, "--set", "redis.auth.password=r",
                 "--set", "mongodb.auth.rootPassword=root-pw", "--set", "mongodb.auth.password=app-pw"]
        app = {"mysec.mongodb-username": "app", "mysec.mongodb-password": "app-pw", "mysec.redis-password": "r"}
        done = self.live(app, *given)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotEqual(self.live({**app, "mysec.mongodb-password": "other"}, *given).returncode, 0)


@needs_helm
class BundledStoresAsTheSubchartsReadThem(unittest.TestCase):
    """The subcharts' precedence and templating decide which password and Secret are in effect."""

    MONGO = ["--set", "mongodb.auth.existingSecret=mysec"]

    def live(self, held: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
        pairs = [a for k, v in held.items() for a in ("--set-string", f"probe.secrets.{k}={v}")]
        with probe_chart() as chart:
            return helm(*NO_PASSWORDS, *EXISTING, *args, *pairs, chart=chart)

    def test_the_global_redis_password_is_the_one_in_effect(self) -> None:
        held = {"mysec.redis-password": "Y"}
        done = self.live(held, *self.MONGO, "--set", "global.redis.password=Y")
        self.assertEqual(done.returncode, 0, done.stderr)
        done = self.live({"mysec.redis-password": "X"}, *self.MONGO,
                         "--set", "global.redis.password=Y", "--set", "redis.auth.password=X")
        self.assertIn("the bundled Redis would not use it", done.stderr)

    def test_a_password_redis_generates_is_still_refused(self) -> None:
        done = self.live({}, *self.MONGO, "--set", "global.redis.other=1")
        self.assertIn("the bundled Redis would not use it", done.stderr)

    def templated_password(self, body: str, held: dict[str, str]) -> subprocess.CompletedProcess[str]:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as values_file:
            values_file.write(body)
            values_file.flush()
            return self.live(held, "-f", values_file.name)

    def test_a_templated_password_is_compared_as_the_subchart_renders_it(self) -> None:
        mongo = "mongodb:\n  auth:\n    existingSecret: mysec\n"
        redis = "redis:\n  auth:\n    existingSecret: mysec\n"
        template = '"{{ .Release.Name }}-{{ .Chart.Name }}-pw"'
        cases = (
            ("redis", f"{mongo}redis:\n  auth:\n    password: {template}\n",
             {"mysec.redis-password": "ci-redis-pw"}, "Redis"),
            ("global redis", f"{mongo}global:\n  redis:\n    password: {template}\n",
             {"mysec.redis-password": "ci-redis-pw"}, "Redis"),
            ("mongodb root", f"{redis}mongodb:\n  auth:\n    rootPassword: {template}\n",
             {"mysec.mongodb-username": "root", "mysec.mongodb-password": "ci-mongodb-pw"}, "MongoDB"),
            ("mongodb user", f"{redis}mongodb:\n  auth:\n    rootPassword: x\n    usernames: [app]\n"
             f"    databases: [es]\n    passwords: [{template}]\n",
             {"mysec.mongodb-username": "app", "mysec.mongodb-password": "ci-mongodb-pw"}, "MongoDB"),
        )
        for name, body, held, store in cases:
            key = "mysec.redis-password" if store == "Redis" else "mysec.mongodb-password"
            with self.subTest(name=name):
                done = self.templated_password(body, held)
                self.assertEqual(done.returncode, 0, done.stderr)
                # The template itself, escaped for --set-string.
                done = self.templated_password(body, {**held, key: r"\{\{ .Release.Name \}\}-pw"})
                self.assertIn(f"the bundled {store} would not use it", done.stderr)

    def test_a_templated_name_reads_the_subcharts_own_chart(self) -> None:
        for store, chart, others in (("redis", "redis", self.MONGO), ("mongodb", "mongodb", [])):
            with self.subTest(store=store):
                secret = f"ci-{chart}-login"
                others = others or ["--set", f"redis.auth.existingSecret={secret}"]
                others = [a.replace("mysec", secret) for a in others]
                body = (f'{store}:\n  auth:\n    existingSecret: '
                        '"{{ .Release.Name }}-{{ .Chart.Name }}-login"\n')
                done = self.templated(body, *others, "--set",
                                      f"secretManagement.existingSecrets.appSecretName={secret}")
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_renamed_subchart_secret_is_still_protected(self) -> None:
        done = self.live({}, "--is-upgrade", "--set", "redis.fullnameOverride=cache", *self.MONGO,
                         "--set", "redis.auth.existingSecret=cache", "--set", "mongodb.auth.rootPassword=m",
                         "--set", "probe.owned.cache=true", "--set-string", "probe.secrets.cache.redis-password=r",
                         "--set-string", "probe.secrets.mysec.redis-password=r")
        self.assertIn("kubectl annotate secret cache ", done.stderr)

    def templated(self, body: str, *args: str) -> subprocess.CompletedProcess[str]:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as values_file:
            values_file.write(body)
            values_file.flush()
            return self.live({}, *args, "-f", values_file.name)

    def test_a_templated_store_secret_name_and_key_are_resolved(self) -> None:
        name = '"{{ .Release.Name }}-login"'
        done = self.templated(
            f"mongodb:\n  auth:\n    existingSecret: {name}\n"
            f"redis:\n  auth:\n    existingSecret: {name}\n"
            '    existingSecretPasswordKey: "{{ .Release.Name }}-key"\n',
            "--set", "secretManagement.existingSecrets.appSecretName=ci-login")
        self.assertEqual(done.returncode, 0, done.stderr)
        app = env_of([d for d in yaml.safe_load_all(done.stdout) if d])
        self.assertEqual(ref(app["REDIS_PASSWORD"]), ("ci-login", "ci-key"))

    def test_a_templated_name_of_the_subcharts_own_secret_is_still_protected(self) -> None:
        done = self.templated('redis:\n  auth:\n    existingSecret: "{{ .Release.Name }}-redis"\n', *self.MONGO,
                              "--is-upgrade", "--set", "mongodb.auth.rootPassword=m",
                              "--set", "probe.owned.ci-redis=true", "--set-string", "probe.secrets.ci-redis.redis-password=r",
                              "--set-string", "probe.secrets.mysec.redis-password=r")
        self.assertIn("kubectl annotate secret ci-redis ", done.stderr)

    def test_an_upgrade_with_your_own_mongodb_account_and_the_subcharts_secret_renders(self) -> None:
        held = {"mysec.mongodb-username": "pipeshub_app", "mysec.mongodb-password": "app-pw",
                "mysec.redis-password": "r", "ci-mongodb.mongodb-root-password": "other"}
        done = self.live(held, "--set", "redis.auth.existingSecret=mysec", "--is-upgrade",
                         "--set", "mongodb.auth.rootPassword=other", "--set", "mongodb.auth.replicaSetKey=k")
        self.assertEqual(done.returncode, 0, done.stderr)


@needs_helm
class SuppliedEtcdCertificatesRestartTheirReaders(unittest.TestCase):
    ARGS = [*BASE, "--set", "etcd.enabled=true", "--set", "config.sandboxMode=broker",
            *[a for k, v in (("server", "s"), ("app", "a"), ("sandboxBroker", "b"))
              for a in ("--set", f"etcd.tls.existingSecrets.{k}={v}")],
            "--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log"]
    KEY = "pipeshub.ai/etcd-tls-checksum"

    def checksums(self, **certs: str) -> dict[str, str | None]:
        """The annotation of every pod that mounts a certificate, with these (s, a, b) certificates and CAs live."""
        held = [a for name, cert in certs.items() for key in ("tls", "ca")
                for a in ("--set-string", f"probe.secrets.{name}.{key}\\.crt={cert}")]
        with probe_chart() as chart:
            done = helm(*self.ARGS, *held, chart=chart)
        self.assertEqual(done.returncode, 0, done.stderr)
        return {d["metadata"]["name"]: (d["spec"]["template"]["metadata"].get("annotations") or {}).get(self.KEY)
                for d in yaml.safe_load_all(done.stdout)
                if d and d["kind"] == "Deployment"
                and any(v.get("name") == "etcd-tls" for v in d["spec"]["template"]["spec"].get("volumes", []))}

    def test_a_renewed_certificate_restarts_only_the_pods_that_hold_it(self) -> None:
        first = self.checksums(s="server", a="app", b="broker")
        self.assertEqual(set(first), {APP, f"{APP}-etcd", f"{APP}-parsing", f"{APP}-sandbox-broker"})
        self.assertTrue(all(first.values()), first)
        for secret, readers in (("s", {f"{APP}-etcd"}), ("a", {APP, f"{APP}-parsing"}),
                                ("b", {f"{APP}-sandbox-broker"})):
            with self.subTest(secret=secret):
                renewed = self.checksums(**{"s": "server", "a": "app", "b": "broker", secret: "renewed"})
                self.assertEqual({n for n in first if first[n] != renewed[n]}, readers)

    def test_without_a_cluster_to_read_there_is_no_annotation(self) -> None:
        self.assertEqual(set(self.checksums().values()), {None})


@needs_helm
class OnePodStoresReleaseTheirDiskFirst(unittest.TestCase):
    """A second pod cannot attach the old pod's ReadWriteOnce claim, or open its data directory, so the old one goes first."""

    def test_no_single_replica_deployment_surges_onto_its_disk(self) -> None:
        checked = set()
        for preset, args in EVERYTHING.items():
            rendered = docs(*BASE, *args)
            claims = {d["metadata"]["name"]: d["spec"]["accessModes"] for d in rendered
                      if d["kind"] == "PersistentVolumeClaim"}
            for d in rendered:
                # The app has rollout settings of its own (pipeshub-ai.appRollout).
                if d["kind"] != "Deployment" or d["metadata"]["name"] == APP:
                    continue
                volumes = d["spec"]["template"]["spec"].get("volumes", [])
                disks = [v["persistentVolumeClaim"]["claimName"] for v in volumes if "persistentVolumeClaim" in v]
                if not any("ReadWriteMany" not in claims.get(c, ["ReadWriteOnce"]) for c in disks):
                    continue
                checked.add(d["metadata"]["name"])
                strategy = d["spec"].get("strategy", {})
                with self.subTest(preset=preset, deployment=d["metadata"]["name"]):
                    if strategy.get("type") != "Recreate":
                        rolling = strategy.get("rollingUpdate", {})
                        self.assertEqual((rolling.get("maxSurge"), rolling.get("maxUnavailable")), (0, 1), strategy)
        self.assertIn(f"{APP}-etcd", checked)


@needs_helm
class SwitchingToYourOwnSecrets(unittest.TestCase):
    """An upgrade that stops writing a Secret deletes it, unless the live object is marked to be kept."""

    INLINE_TO_OWN = ["--set", "secretManagement.existingSecrets.enabled=true"]

    def upgrade(self, secret: str, *args: str, owned: bool = True, keep: bool = False,
                install: bool = False) -> subprocess.CompletedProcess[str]:
        marks = [a for flag, on in (("owned", owned), ("keep", keep)) if on
                 for a in ("--set", f"probe.{flag}.{secret}=true")]
        held = [a for key, value in (("secret-key", "ci-secret-key"), ("mongodb-password", "m"), ("mongodb-root-password", "m"),
                                     ("redis-password", "r"))
                for name in (APP_SECRET, "ci-mongodb", "ci-redis", "mysec")
                for a in ("--set-string", f"probe.secrets.{name}.{key}={value}")]
        # The Bitnami chart wants the root password on an upgrade render that cannot read the cluster.
        root = ["--set", "mongodb.auth.rootPassword=m"]
        with probe_chart() as chart:
            return helm(*DIND, *([] if install else ["--is-upgrade"]), *held, *marks, *args, *root, chart=chart)

    def cases(self) -> list[tuple[str, list[str]]]:
        app = lambda name: [*self.INLINE_TO_OWN, "--set", f"secretManagement.existingSecrets.appSecretName={name}",
                            "--set", f"mongodb.auth.existingSecret={name}", "--set", f"redis.auth.existingSecret={name}"]
        inline = [*SECRETS, "--set", "mongodb.auth.replicaSetKey=k"]
        return [
            (APP_SECRET, app(APP_SECRET)),
            (APP_SECRET, app("mysec")),
            (APP_SECRET, [*EXTERNAL, *store_refs(APP_SECRET)]),
            ("ci-mongodb", [*inline, "--set", "mongodb.auth.existingSecret=ci-mongodb"]),
            ("ci-redis", [*inline, "--set", "redis.auth.existingSecret=ci-redis"]),
        ]

    def test_a_secret_the_upgrade_would_delete_is_refused_with_the_command(self) -> None:
        for secret, args in self.cases():
            with self.subTest(secret=secret, args=args[-1]):
                done = self.upgrade(secret, *args)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(f"kubectl annotate secret {secret} --namespace default helm.sh/resource-policy=keep",
                              done.stderr)

    def test_it_renders_once_the_live_secret_is_kept(self) -> None:
        for secret, args in self.cases():
            with self.subTest(secret=secret, args=args[-1]):
                done = self.upgrade(secret, *args, keep=True)
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_secret_external_secrets_writes_is_left_alone(self) -> None:
        done = self.upgrade(APP_SECRET, *EXTERNAL, *store_refs(APP_SECRET),
                            "--set", f"probe.external.{APP_SECRET}=true")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_another_namespace_or_an_owner_means_it_is_not_helms(self) -> None:
        args = self.cases()[0][1]
        for name, mark in (("namespace", f"probe.otherNamespace.{APP_SECRET}=true"),
                           ("owner", f"probe.ownerKind.{APP_SECRET}=SealedSecret")):
            with self.subTest(name=name):
                done = self.upgrade(APP_SECRET, *args, "--set", mark)
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_secret_the_release_does_not_own_and_an_install_are_left_alone(self) -> None:
        for secret, args in self.cases():
            with self.subTest(secret=secret, args=args[-1]):
                done = self.upgrade(secret, *args, owned=False)
                self.assertEqual(done.returncode, 0, done.stderr)
                done = self.upgrade(secret, *args, install=True)
                self.assertNotIn("kubectl annotate", done.stderr)


@needs_helm
class LeavingExternalSecrets(unittest.TestCase):
    """Kubernetes deletes the Secret an ExternalSecret owns once the upgrade removes that ExternalSecret."""

    RELEASE_IT = ("kubectl delete externalsecret ci-pipeshub-ai-externalsecret --namespace default "
                  "--cascade=orphan")
    COPY_IT = f"kubectl get secret {APP_SECRET} --namespace default -o yaml"
    TO_EXISTING = ["--set", "secretManagement.existingSecrets.enabled=true",
                   "--set", f"secretManagement.existingSecrets.appSecretName={APP_SECRET}",
                   "--set", f"mongodb.auth.existingSecret={APP_SECRET}", "--set", f"redis.auth.existingSecret={APP_SECRET}",
                   "--set", "mongodb.auth.rootPassword=m"]
    TO_INLINE = [*SECRETS, "--set", "secretKey=", "--set", "mongodb.auth.replicaSetKey=k"]

    def upgrade(self, args: list[str], *marks: str, external_secret: str = "release",
                owned_by: str = "ExternalSecret") -> subprocess.CompletedProcess[str]:
        held = [a for key, value in (("secret-key", "K"), ("mongodb-password", "m"), ("mongodb-root-password", "m"),
                                     ("redis-password", "r"))
                for a in ("--set-string", f"probe.secrets.{APP_SECRET}.{key}={value}")]
        owner = ["--set", f"probe.ownerKind.{APP_SECRET}={owned_by}"] if owned_by else []
        with probe_chart() as chart:
            return helm(*DIND, "--is-upgrade", *held, *owner, "--set", f"probe.externalSecret={external_secret}",
                        "--set", f"probe.external.{APP_SECRET}=true", *marks, *args, chart=chart)

    def test_the_upgrade_is_refused_with_the_command(self) -> None:
        for name, args in (("existing", self.TO_EXISTING), ("inline", self.TO_INLINE)):
            with self.subTest(to=name):
                done = self.upgrade(args)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(self.RELEASE_IT, done.stderr)
                self.assertIn(self.COPY_IT, done.stderr)
                self.assertLess(done.stderr.index(self.COPY_IT), done.stderr.index(self.RELEASE_IT))

    def test_it_renders_once_the_secret_is_released_or_the_external_secret_kept(self) -> None:
        for name, args in (("existing", self.TO_EXISTING), ("inline", self.TO_INLINE)):
            with self.subTest(to=name):
                for done in (self.upgrade(args, owned_by=""), self.upgrade(args, external_secret="keep")):
                    self.assertEqual(done.returncode, 0, done.stderr)

    def test_your_own_external_secret_is_left_alone(self) -> None:
        for done in (self.upgrade(self.TO_EXISTING, external_secret="theirs"),
                     self.upgrade(self.TO_EXISTING, "--set", f"probe.ownerName.{APP_SECRET}=mine")):
            self.assertEqual(done.returncode, 0, done.stderr)

    def test_an_owner_of_another_kind_is_left_alone(self) -> None:
        done = self.upgrade(self.TO_EXISTING, owned_by="SealedSecret")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_every_secret_in_use_is_checked(self) -> None:
        marks = ["--set", "probe.ownerKind.other=ExternalSecret"]
        for value in ("secretManagement.existingSecrets.mongodbSecretName",
                      "secretManagement.existingSecrets.redisSecretName",
                      "secretManagement.existingSecrets.neo4jSecretName",
                      "secretManagement.existingSecrets.arangoSecretName",
                      "secretManagement.existingSecrets.qdrantSecretName"):
            with self.subTest(value=value):
                held = ["--set", "probe.secrets.other.mongodb-password=m", "--set", "probe.secrets.other.redis-password=r"]
                done = self.upgrade(self.TO_EXISTING, *marks, *held, "--set", f"{value}=other",
                                    "--set", "secretManagement.allowSeparateStoreSecrets=true", owned_by="")
                self.assertIn("Secret other belongs to ExternalSecret", done.stderr)

    def test_staying_on_external_secrets_is_not_refused(self) -> None:
        done = self.upgrade([*EXTERNAL, *store_refs(APP_SECRET), "--set", "mongodb.auth.rootPassword=m"])
        self.assertEqual(done.returncode, 0, done.stderr)


@needs_helm
class SeparateStoreSecretsOverride(unittest.TestCase):
    OVERRIDE = ["--set", "secretManagement.allowSeparateStoreSecrets=true"]

    def test_it_is_needed_and_enough_when_the_secrets_cannot_be_read(self) -> None:
        for name, mode in (("existing", EXISTING), ("external", EXTERNAL)):
            with self.subTest(mode=name):
                args = [*DIND, *mode, *store_refs("other")]
                refused = helm(*args)
                self.assertIn("secretManagement.allowSeparateStoreSecrets=true", refused.stderr)
                done = helm(*args, *self.OVERRIDE)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("allowSeparateStoreSecrets", notes(*BASE, *args, *self.OVERRIDE))

    def test_it_does_not_accept_random_store_passwords(self) -> None:
        done = helm(*DIND, *EXISTING, *self.OVERRIDE)
        self.assertIn("Set mongodb.auth.existingSecret=", done.stderr)

    def test_it_does_not_accept_one_secret_that_cannot_be_read(self) -> None:
        with probe_chart() as chart:
            done = helm(*DIND, *EXISTING, *store_refs("other"), *self.OVERRIDE,
                        "--set-string", "probe.secrets.mysec.mongodb-password=m",
                        "--set-string", "probe.secrets.mysec.redis-password=r", chart=chart)
        self.assertIn("the bundled MongoDB would not use it", done.stderr)

    def test_it_does_not_accept_live_values_that_differ(self) -> None:
        held = {"mysec.mongodb-password": "m", "mysec.redis-password": "r",
                "other.mongodb-root-password": "x", "other.redis-password": "r"}
        pairs = [a for k, v in held.items() for a in ("--set-string", f"probe.secrets.{k}={v}")]
        with probe_chart() as chart:
            done = helm(*DIND, *EXISTING, *store_refs("other"), *self.OVERRIDE, *pairs, chart=chart)
        self.assertIn("the bundled MongoDB would not use it", done.stderr)


@needs_helm
class NumbersInAValuesFile(unittest.TestCase):
    def render(self, line: str) -> subprocess.CompletedProcess[str]:
        rest = [a for flag, value in zip(BASE[::2], BASE[1::2]) if not value.startswith("secretKey=")
                for a in (flag, value)]
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as values_file:
            values_file.write(line + "\n")
            values_file.flush()
            return helm(*rest, "-f", values_file.name)

    def test_a_numeric_key_is_refused_rather_than_rewritten(self) -> None:
        self.assertIn("secretKey must be a string", self.render("secretKey: 1234567").stderr)
        quoted = self.render('secretKey: "1234567"')
        self.assertEqual(quoted.returncode, 0, quoted.stderr)
        app = named([d for d in yaml.safe_load_all(quoted.stdout) if d], "Secret", APP_SECRET)
        self.assertEqual(base64.b64decode(app["data"]["secret-key"]), b"1234567")

    def test_a_number_in_the_charts_own_values_file_is_refused(self) -> None:
        rest = [a for flag, value in zip(BASE[::2], BASE[1::2]) if not value.startswith("secretKey=")
                for a in (flag, value)]
        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "pipeshub-ai"
            shutil.copytree(CHART, chart)
            values = (chart / "values.yaml").read_text(encoding="utf-8")
            changed = re.sub(r"(?m)^secretKey:.*$", "secretKey: 0123", values)
            self.assertNotEqual(changed, values)
            (chart / "values.yaml").write_text(changed, encoding="utf-8")
            self.assertIn("secretKey must be a string", helm(*rest, chart=chart).stderr)


@needs_helm
class PullSecretsReachEveryPod(unittest.TestCase):
    """T5."""

    def test_every_pod_has_the_global_pull_secrets(self) -> None:
        for name, args in EVERYTHING.items():
            with self.subTest(preset=name):
                specs = pods(docs(*BASE, *args, "--set", "global.imagePullSecrets[0].name=registry-login"))
                self.assertTrue(specs)
                missing = [pod for pod, spec in specs.items()
                           if spec.get("imagePullSecrets") != [{"name": "registry-login"}]]
                self.assertEqual(missing, [])

    def test_the_local_list_is_merged_on_the_charts_own_pods(self) -> None:
        specs = pods(docs(*BASE, "--set", "global.imagePullSecrets={a,b}", "--set", "imagePullSecrets[0].name=b",
                          "--set", "imagePullSecrets[1].name=c"))
        for pod in (f"Deployment/{APP}", f"StatefulSet/{APP}-neo4j", f"StatefulSet/{APP}-qdrant"):
            self.assertEqual(specs[pod]["imagePullSecrets"], [{"name": "a"}, {"name": "b"}, {"name": "c"}], pod)


@needs_helm
class InstallNotes(unittest.TestCase):
    def test_a_moving_image_tag_is_warned_about(self) -> None:
        for tag in ("latest", "slim", "latest-slim"):
            with self.subTest(tag=tag):
                self.assertIn(f"image.tag={tag} moves", notes(*BASE, "--set", f"image.tag={tag}"))
        for args in ([], ["--set", "image.tag=1.3.0-slim"],
                     ["--set", "image.tag=latest", "--set", "image.digest=sha256:" + "0" * 64]):
            with self.subTest(args=args):
                self.assertNotIn(" moves.", notes(*BASE, *args))

    def test_the_key_backup_is_saved_to_a_file_not_printed(self) -> None:
        text = notes(*BASE)
        self.assertIn("After an uninstall or reinstall that Secret is the only copy of the key.", text)
        self.assertIn(f"(umask 077; kubectl get secret {APP_SECRET} --namespace default -o yaml > {APP_SECRET}-backup.yaml)",
                      text)
        for line in text.splitlines():
            # The one-time setup token is meant to be read off the screen; every other read of the Secret is not.
            if "kubectl get secret" in line and APP_SECRET in line and "jsonpath='{.data.setup-token}'" not in line:
                self.assertIn(">", line.split("-o yaml")[-1], line)

    def uninstall_notes(self, *args: str) -> tuple[str, str]:
        text = notes(*BASE, *args)
        kept, deleted = text.split("`helm uninstall` keeps:")[1].split("It deletes the rest")
        return kept, deleted.split("Installing again")[0]

    def test_what_uninstall_keeps_matches_the_resource_policy(self) -> None:
        args = ["--set", "neo4j.enabled=false", "--set", "arango.enabled=true",
                "--set", "arango.auth.rootPassword=ci-arango", "--set", "etcd.enabled=true"]
        kept, deleted = self.uninstall_notes(*args)
        for d in docs(*BASE, *args):
            if (d["metadata"].get("annotations") or {}).get("helm.sh/resource-policy") == "keep":
                self.assertRegex(kept, rf'{d["kind"]} {d["metadata"]["name"]} ')
        self.assertIn("StatefulSets", kept)
        self.assertIn("etcd certificates", deleted)
        self.assertNotIn("External Secrets", deleted)

    def test_with_your_own_secrets_none_of_the_charts_is_listed(self) -> None:
        kept, _ = self.uninstall_notes("--set", "persistence.enabled=false", *EXISTING, *store_refs("mysec"))
        self.assertIn("the Secrets you created", kept)
        self.assertNotIn("PersistentVolumeClaim ci-pipeshub-ai (", kept)
        self.assertNotIn(APP_SECRET, kept)

    def test_a_standalone_mongodb_volume_is_named_as_deleted(self) -> None:
        standalone = ["--set", "mongodb.architecture=standalone"]
        self.assertIn("DELETES the standalone MongoDB's volume", self.uninstall_notes(*standalone)[1])
        kept_volume = [*standalone, "--set", "mongodb.persistence.resourcePolicy=keep"]
        self.assertNotIn("DELETES", self.uninstall_notes(*kept_volume)[1])


# Release values as the README of v1.3.0 passed them.
RELEASED = "v1.3.0"
RELEASED_VALUES = [*SECRETS, "--set", "mongodb.auth.replicaSetKey=ci-key"]


def identity(rendered: list[dict[str, Any]]) -> dict[str, Any]:
    """The names, selectors, claims and Secret references an upgrade must not change."""
    out: dict[str, Any] = {}
    for d in rendered:
        key = f'{d["kind"]}/{d["metadata"]["name"]}'
        if d["kind"] == "Secret":
            out[key] = sorted(d.get("data", {}))
        elif d["kind"] == "PersistentVolumeClaim":
            out[key] = d["spec"]
        elif d["kind"] in {"Deployment", "StatefulSet"}:
            spec = d["spec"]["template"]["spec"]
            containers = [*(spec.get("initContainers") or []), *spec["containers"]]
            mounted = {m["name"] for c in containers for m in c.get("volumeMounts") or []}
            refs = sorted({ref(e["valueFrom"]) for c in containers
                           for e in c.get("env", []) if "secretKeyRef" in e.get("valueFrom", {})
                           and not e["valueFrom"]["secretKeyRef"].get("optional")}
                          # A key a release moved from a variable to a file is still read from the same Secret, if a container mounts it.
                          | {(v["secret"]["secretName"], item["key"]) for v in spec.get("volumes", [])
                             for item in v.get("secret", {}).get("items", []) if v["name"] in mounted and not v["secret"].get("optional")})
            out[key] = {
                "selector": d["spec"]["selector"],
                "claims": d["spec"].get("volumeClaimTemplates"),
                "serviceName": d["spec"].get("serviceName"),
                "volumes": sorted((v["name"], yaml.safe_dump(v)) for v in spec.get("volumes", [])
                                  if "persistentVolumeClaim" in v or "secret" in v),
                "secretRefs": refs,
            }
    return out


class SecretFileIdentity(unittest.TestCase):
    def test_a_secret_file_counts_only_where_a_container_mounts_it(self) -> None:
        for mounts, refs in (([{"name": "secret-key", "mountPath": "/run/key"}], [("s", "secret-key")]), ([], [])):
            pod = {"containers": [{"name": "app", "volumeMounts": mounts}],
                   "volumes": [{"name": "secret-key", "secret": {"secretName": "s", "items": [{"key": "secret-key", "path": "k"}]}}]}
            app = {"kind": "Deployment", "metadata": {"name": "app"}, "spec": {"selector": {}, "template": {"spec": pod}}}
            self.assertEqual(identity([app])["Deployment/app"]["secretRefs"], refs)


@needs_helm
class UpgradeFromTheLatestRelease(unittest.TestCase):
    """T6."""

    def released_chart(self, into: str) -> Path:
        ref_name = os.environ.get("HELM_UPGRADE_BASELINE") or RELEASED
        archive = subprocess.run(["git", "-C", str(REPO), "archive", ref_name, "deployment/helm/pipeshub-ai",
                                  "deployment/helm/vendor"], capture_output=True, check=False)
        if archive.returncode:
            self.skipTest(f"{ref_name} is not in this checkout: {archive.stderr.decode()[:200]}")
        subprocess.run(["tar", "-x", "-C", into], input=archive.stdout, check=True)
        chart = Path(into) / "deployment" / "helm" / "pipeshub-ai"
        subprocess.run(["helm", "dependency", "build", str(chart)], capture_output=True, check=True)
        return chart

    def test_nothing_an_upgrade_depends_on_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_chart = self.released_chart(tmp)
            for name, args in (("default", []), ("builtin", ["--set", "mongodb.enabled=false",
                                                            "--set", "mongodb.builtin.enabled=true"])):
                with self.subTest(preset=name):
                    old = identity(docs(*RELEASED_VALUES, *args, chart=old_chart))
                    new = identity(docs(*RELEASED_VALUES, *args))
                    self.assertTrue(old)
                    for key, was in old.items():
                        self.assertIn(key, new)
                        now = new[key]
                        if key.startswith("Secret/"):
                            self.assertLessEqual(set(was), set(now), key)
                        elif isinstance(now, dict) and "secretRefs" in now:
                            self.assertLessEqual(set(was.pop("secretRefs")), set(now.pop("secretRefs")), key)
                            self.assertLessEqual(set(was.pop("volumes")), set(now.pop("volumes")), key)
                            self.assertEqual(was, now, key)
                        else:
                            self.assertEqual(was, now, key)


if __name__ == "__main__":
    unittest.main()
