"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

An upgrade that renames the release (fullnameOverride, nameOverride, chart name) is refused, because the stores'
StatefulSets and PVCs would be recreated empty under new names.

- RR-1: the decision (`pipeshub-ai.renameCheck.olds` and `.fail`, driven through a scratch chart since `helm template`
  cannot look up cluster objects): a fresh install (nothing found) and an unchanged upgrade (installed names equal this
  render's) pass; a renamed upgrade fails naming the old and new prefix, and how to proceed.
- RR-2: `allowRename=true` lets a renamed upgrade through (the check is not rendered at all).
- RR-4: the real `_rename.tpl` (`renameCheck`, lookup the only thing replaced) run against the objects the real chart
  renders, labelled with the release annotation as Helm adds them: unchanged upgrades pass; a rename is refused by the app
  Deployment alone, by any one store StatefulSet alone, by the arango or etcd Deployment alone, and by any one of the
  chart's own volume claims alone (every workload gone, the data left); `allowRename`, a fresh install, another
  release's objects and a subchart's claim pass; a release named like a store (`mongodb-qdrant`) is not refused. Each
  guard has a test that fails if it is removed. Complete by construction: every claim of every chart variant, the
  StatefulSets' claims as the controller labels them included, is refused on a rename when its name follows the
  fullname and never refused when it does not; the subchart list in `_rename.tpl` is Chart.yaml's.
- RR-5: `allowRename=true` is called out in NOTES (it persists under `--reuse-values`), and the values comments say so and
  that `mongodb.fullnameOverride` is unsupported.
- RR-3: the real chart wires the check into its always-rendered Deployment, and renders (a no-op, as lookup returns
  nothing) as a fresh install and as an upgrade, with and without allowRename.
"""

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from test_node_logging import CHART
from test_operator_settings import BASE

FULLNAME = "new-app"
# A single-replica local render; an upgrade render also needs the MongoDB keys a live upgrade reads from the cluster.
LOCAL = ["-f", str(CHART / "values-local.yaml"), "--set", "mongodb.auth.replicaSetKey=ci", "--set", "mongodb.auth.rootPassword=ci"]


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class RenameDecision(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="pxh-rename-")
        chart = Path(cls._tmp.name)
        (chart / "templates").mkdir()
        (chart / "Chart.yaml").write_text("apiVersion: v2\nname: probe\nversion: 0.0.0\n", encoding="utf-8")
        shutil.copy(CHART / "templates" / "_rename.tpl", chart / "templates" / "_rename.tpl")
        (chart / "templates" / "probe.yaml").write_text(
            '{{- if not .Values.allowRename }}\n'
            '{{- $olds := include "pipeshub-ai.renameCheck.olds" (dict "found" .Values.found "fullname" .Values.fullname) }}\n'
            '{{- $app := include "pipeshub-ai.renameCheck.appOld" (dict "found" .Values.found "fullname" .Values.fullname) }}\n'
            '{{- include "pipeshub-ai.renameCheck.fail" (dict "olds" $olds "app" $app "fullname" .Values.fullname "release" "rel") }}\n'
            '{{- end }}\n'
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\n",
            encoding="utf-8")
        cls.chart = chart

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def render(self, found: list[dict], allow: bool = False) -> subprocess.CompletedProcess:
        return subprocess.run(["helm", "template", "rel", str(self.chart), "--set-json", f"found={json.dumps(found)}",
                               "--set", f"fullname={FULLNAME}", "--set", f"allowRename={str(allow).lower()}"],
                              capture_output=True, text=True, timeout=60)

    def test_rr_1_fresh_install_renders(self) -> None:
        self.assertEqual(self.render([]).returncode, 0)

    def test_rr_1_unchanged_upgrade_renders(self) -> None:
        found = [{"name": FULLNAME, "role": "app"}, {"name": f"{FULLNAME}-neo4j", "role": "neo4j"},
                 {"name": f"{FULLNAME}-kafka", "role": "kafka"}]
        self.assertEqual(self.render(found).returncode, 0)

    def test_rr_1_renamed_upgrade_fails_with_old_and_new_name_and_the_way_out(self) -> None:
        found = [{"name": "old-app", "role": "app"}, {"name": "old-app-qdrant", "role": "qdrant"}]
        out = self.render(found)
        self.assertNotEqual(out.returncode, 0)
        for text in ('"old-app"', f'"{FULLNAME}"', "allowRename=true", "fullnameOverride", "secretKey"):
            self.assertIn(text, out.stderr)

    def test_rr_1_two_old_prefixes_do_not_become_one_secret_name(self) -> None:
        found = [{"name": "old-app", "role": "app"}, {"name": "older-app-qdrant", "role": "qdrant"}]
        out = self.render(found)
        self.assertIn("secretKey", out.stderr)
        self.assertNotIn("older-app-secrets", out.stderr)

    def test_rr_1_the_key_is_copied_from_the_app_secret_not_a_list_of_prefixes(self) -> None:
        found = [{"name": "old-app", "role": "app"}, {"name": "older-app-qdrant", "role": "qdrant"}]
        out = self.render(found)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("Secret old-app-secrets", out.stderr)
        self.assertNotIn(",older-app-secrets", out.stderr)

    def test_rr_1_a_store_rename_names_no_secret_from_its_prefix(self) -> None:
        found = [{"name": FULLNAME, "role": "app"}, {"name": "old-app-zookeeper", "role": "zookeeper"}]
        out = self.render(found)
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("old-app-secrets", out.stderr)
        self.assertIn("reads SECRET_KEY from", out.stderr)

    def test_rr_1_one_renamed_store_alone_fails(self) -> None:
        found = [{"name": FULLNAME, "role": "app"}, {"name": "old-app-zookeeper", "role": "zookeeper"}]
        out = self.render(found)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn('"old-app"', out.stderr)

    def test_rr_2_allow_rename_lets_a_renamed_upgrade_through(self) -> None:
        self.assertEqual(self.render([{"name": "old-app", "role": "app"}], allow=True).returncode, 0)


BASE_HELM = ["--set", "secretKey=ci", "--set", "mongodb.auth.rootPassword=ci", "--set", "redis.auth.password=ci",
             "--set", "neo4j.auth.password=ci", "--set", "qdrant.apiKey=ci", "--set", "mongodb.auth.usernames[0]=p",
             "--set", "mongodb.auth.passwords[0]=p", "--set", "mongodb.auth.databases[0]=p",
             "--set", "mongodb.auth.replicaSetKey=ci", "-f", str(CHART / "values-local.yaml")]


KINDS = {"Deployment": ("apps/v1", "deploys"), "StatefulSet": ("apps/v1", "stss"), "PersistentVolumeClaim": ("v1", "pvcs")}


def installed(release: str, namespace: str = "ns", *args: str) -> tuple[list, list, list]:
    """The Deployments, StatefulSets and volume claims the real chart renders, annotated as Helm annotates installed ones."""
    out = subprocess.run(["helm", "template", release, str(CHART), "-n", namespace, *BASE_HELM, *args],
                         capture_output=True, text=True, timeout=120, check=True).stdout
    found: dict[str, list] = {kind: [] for kind in KINDS}
    for obj in yaml.safe_load_all(out):
        if not obj or obj["kind"] not in KINDS:
            continue
        obj["metadata"]["annotations"] = {**(obj["metadata"].get("annotations") or {}),
                                          "meta.helm.sh/release-name": release, "meta.helm.sh/release-namespace": namespace}
        found[obj["kind"]].append(obj)
        found["PersistentVolumeClaim"].extend(statefulset_claims(obj))
    return found["Deployment"], found["StatefulSet"], found["PersistentVolumeClaim"]


def statefulset_claims(obj: dict) -> list[dict]:
    """The claims the StatefulSet controller creates for ordinal 0: named <template>-<set>-0, labelled with the
    template's labels and then the set's selector labels, with no Helm annotation."""
    if obj["kind"] != "StatefulSet":
        return []
    selector = obj["spec"]["selector"].get("matchLabels", {})
    return [{"kind": "PersistentVolumeClaim",
             "metadata": {"name": f'{t["metadata"]["name"]}-{obj["metadata"]["name"]}-0',
                          "labels": {**(t["metadata"].get("labels") or {}), **selector}}}
            for t in obj["spec"].get("volumeClaimTemplates", [])]


def rendered_claims(release: str, *args: str) -> list[dict]:
    """Every claim a render leads to: the chart's own PVCs (annotated as Helm annotates them) and the StatefulSets'."""
    out = subprocess.run(["helm", "template", release, ".", "-n", "ns", *BASE, *args], cwd=CHART,
                         capture_output=True, text=True, timeout=120, check=True).stdout
    claims = []
    for obj in yaml.safe_load_all(out):
        if obj and obj["kind"] == "PersistentVolumeClaim":
            obj["metadata"]["annotations"] = {**(obj["metadata"].get("annotations") or {}),
                                              "meta.helm.sh/release-name": release}
            claims.append(obj)
        elif obj:
            claims.extend(statefulset_claims(obj))
    return claims


def component(obj: dict) -> str:
    template = obj.get("spec", {}).get("template", {}).get("metadata", {}).get("labels", {})
    return template.get("app.kubernetes.io/component") or obj["metadata"].get("labels", {}).get("app.kubernetes.io/component", "")


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class RenameFilter(unittest.TestCase):
    """RR-4: the production decision path. Only the two `lookup` calls are replaced, by the chart's own rendered objects."""

    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", "."], cwd=CHART, check=True, capture_output=True, timeout=120)
        tpl = (CHART / "templates" / "_rename.tpl").read_text(encoding="utf-8")
        cls.lookups = {}
        for kind, (api, key) in KINDS.items():
            old = f'(lookup "{api}" "{kind}" .Release.Namespace "")'
            cls.lookups[kind] = tpl.count(old)
            tpl = tpl.replace(old, f'(dict "items" .Values.{key})')
        cls._tmp = tempfile.TemporaryDirectory(prefix="pxh-rename-filter-")
        cls.probe = Path(cls._tmp.name)
        (cls.probe / "templates").mkdir()
        (cls.probe / "Chart.yaml").write_text("apiVersion: v2\nname: pipeshub-ai\nversion: 0.0.0\n", encoding="utf-8")
        (cls.probe / "templates" / "_rename.tpl").write_text(tpl, encoding="utf-8")
        shutil.copy(CHART / "templates" / "_helpers.tpl", cls.probe / "templates" / "_helpers.tpl")
        (cls.probe / "templates" / "x.yaml").write_text(
            '{{- include "pipeshub-ai.renameCheck" . }}\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n',
            encoding="utf-8")
        cls.ph = installed("ph")
        cls.other = installed("ph-x", "ns", "--set", "fullnameOverride=phx-full")
        cls.mongo_named = installed("mongodb-qdrant", "ns")
        cls.kv = installed("ph", "ns", "--set", "arango.enabled=true", "--set", "arango.auth.rootPassword=ci",
                         "--set", "etcd.enabled=true")
        cls.mongo_standalone = installed("ph", "ns", "--set", "mongodb.architecture=standalone")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def upgrade(self, release: str, deploys: list, stss: list, pvcs: list | None = None, *args: str,
                install: bool = False) -> subprocess.CompletedProcess:
        values = self.probe / "v.json"
        values.write_text(json.dumps({"deploys": deploys, "stss": stss, "pvcs": pvcs or []}), encoding="utf-8")
        cmd = ["helm", "template", release, str(self.probe), "-n", "ns", "-f", str(values), *args]
        return subprocess.run(cmd if install else [*cmd, "--is-upgrade"], capture_output=True, text=True, timeout=60)

    def assertRefused(self, out: subprocess.CompletedProcess) -> None:
        self.assertNotEqual(out.returncode, 0, "the rename was let through")
        for text in ("allowRename=true", "fullnameOverride", '"renamed"'):
            self.assertIn(text, out.stderr)

    def test_rr_4_unchanged_upgrade_passes(self) -> None:
        self.assertEqual(self.upgrade("ph", *self.ph).returncode, 0)

    def test_rr_4_equal_overrides_pass(self) -> None:
        for arg in ("fullnameOverride=ph-pipeshub-ai", "nameOverride=pipeshub-ai"):
            with self.subTest(arg=arg):
                self.assertEqual(self.upgrade("ph", *self.ph, "--set", arg).returncode, 0)

    def test_rr_4_a_renamed_upgrade_is_refused(self) -> None:
        for arg in ("fullnameOverride=renamed", "nameOverride=other"):
            with self.subTest(arg=arg):
                out = self.upgrade("ph", *self.ph, "--set", arg)
                self.assertNotEqual(out.returncode, 0)
                self.assertIn('"ph-pipeshub-ai"', out.stderr)

    def test_rr_4_the_app_deployment_alone_refuses(self) -> None:
        # The Deployment is matched by the label it really carries, so it guards without any store StatefulSet.
        self.assertRefused(self.upgrade("ph", self.ph[0], [], [], "--set", "fullnameOverride=renamed"))

    def test_rr_4_each_store_statefulset_alone_refuses(self) -> None:
        # The local preset renders the stores the chart guards; the broker pair depends on the message broker in use.
        roles = [r for r in ("kafka", "zookeeper", "neo4j", "qdrant")
                 if any(s["metadata"]["labels"].get("app.kubernetes.io/component") == r for s in self.ph[1])]
        self.assertTrue({"neo4j", "qdrant"} <= set(roles), roles)
        for role in roles:
            with self.subTest(role=role):
                one = [s for s in self.ph[1] if s["metadata"]["labels"].get("app.kubernetes.io/component") == role]
                self.assertEqual(len(one), 1)
                self.assertRefused(self.upgrade("ph", [], one, [], "--set", "fullnameOverride=renamed"))

    def test_rr_4_allow_rename_lets_the_rename_through(self) -> None:
        out = self.upgrade("ph", *self.ph, "--set", "fullnameOverride=renamed", "--set", "allowRename=true")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_rr_4_a_fresh_install_is_not_checked(self) -> None:
        out = self.upgrade("ph", *self.ph, "--set", "fullnameOverride=renamed", install=True)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_rr_4_another_releases_objects_are_not_this_ones(self) -> None:
        deps, stss, pvcs = (self.ph[i] + self.other[i] for i in range(3))
        self.assertEqual(self.upgrade("ph", deps, stss, pvcs).returncode, 0)
        self.assertEqual(self.upgrade("ph-x", deps, stss, pvcs, "--set", "fullnameOverride=phx-full").returncode, 0)
        self.assertNotEqual(self.upgrade("ph-x", deps, stss, pvcs, "--set", "fullnameOverride=phx-new").returncode, 0)

    def test_rr_4_another_releases_stores_alone_do_not_trip_this_release(self) -> None:
        # The annotation filter on the StatefulSets and on the Deployments are each asserted without the other.
        self.assertEqual(self.upgrade("ph", [], self.other[1]).returncode, 0)
        self.assertEqual(self.upgrade("ph", self.other[0], []).returncode, 0)

    def test_rr_4_each_kind_is_looked_up_once(self) -> None:
        self.assertEqual(self.lookups, {kind: 1 for kind in KINDS})

    def test_rr_4_a_claim_alone_refuses_once_every_workload_is_gone(self) -> None:
        # The claims hold the data and outlive their workloads; with only them left, a rename still orphans them.
        pvcs = [p for p in self.kv[2] if "meta.helm.sh/release-name" in p["metadata"].get("annotations", {})
                and not p["metadata"].get("labels", {}).get("helm.sh/chart", "").startswith(("mongodb-", "redis-"))]
        self.assertEqual({component(p) for p in pvcs}, {"", "arango", "etcd"})
        for pvc in pvcs:
            with self.subTest(pvc=pvc["metadata"]["name"]):
                self.assertRefused(self.upgrade("ph", [], [], [pvc], "--set", "fullnameOverride=renamed"))
                self.assertEqual(self.upgrade("ph", [], [], [pvc]).returncode, 0)
                # Made by a chart of another name: a rename of the chart itself must not hide the claim.
                older = json.loads(json.dumps(pvc))
                older["metadata"]["labels"]["helm.sh/chart"] = "pipeshub-0.1.0"
                self.assertRefused(self.upgrade("ph", [], [], [older], "--set", "fullnameOverride=renamed"))

    def test_rr_4_the_arango_and_etcd_deployments_alone_refuse(self) -> None:
        for role in ("arango", "etcd"):
            with self.subTest(role=role):
                one = [d for d in self.kv[0] if component(d) == role]
                self.assertEqual(len(one), 1)
                self.assertRefused(self.upgrade("ph", one, [], [], "--set", "fullnameOverride=renamed"))
                self.assertEqual(self.upgrade("ph", one, [], []).returncode, 0)

    def test_rr_4_a_subcharts_claim_is_not_read_as_the_apps(self) -> None:
        # Bitnami MongoDB's standalone claim is "ph-mongodb", annotated with this release but from another chart.
        claims = [p for p in self.mongo_standalone[2] if p["metadata"]["name"] == "ph-mongodb"]
        self.assertEqual(len(claims), 1, [p["metadata"]["name"] for p in self.mongo_standalone[2]])
        self.assertEqual(self.upgrade("ph", [], [], claims).returncode, 0)
        # Without a component label too: the chart label alone keeps it apart from the app's claim.
        bare = json.loads(json.dumps(claims[0]))
        bare["metadata"]["labels"].pop("app.kubernetes.io/component", None)
        self.assertEqual(self.upgrade("ph", [], [], [bare]).returncode, 0)

    def test_rr_4_a_claim_named_like_a_subchart_by_name_override_still_refuses(self) -> None:
        # nameOverride=redis or mongodb gives the chart's own claims a subchart's name label; only the chart label tells them apart.
        for name in ("redis", "mongodb"):
            pvcs = [p for p in installed("ph", "ns", "--set", f"nameOverride={name}")[2]
                    if not p["metadata"].get("labels", {}).get("helm.sh/chart", "").startswith(("mongodb-", "redis-"))
                    and component(p) in ("", "neo4j", "qdrant", "kafka", "zookeeper", "arango", "etcd")
                    and p["metadata"].get("labels", {}).get("app.kubernetes.io/name") == name]
            self.assertTrue(pvcs, name)
            for pvc in pvcs:
                with self.subTest(name=name, pvc=pvc["metadata"]["name"]):
                    self.assertRefused(self.upgrade("ph", [], [], [pvc], "--set", "fullnameOverride=renamed"))

    def test_rr_4_another_releases_claims_do_not_trip_this_release(self) -> None:
        self.assertEqual(self.upgrade("ph", [], [], self.other[2]).returncode, 0)

    def test_rr_4_the_subchart_list_is_chart_yamls(self) -> None:
        tpl = (CHART / "templates" / "_rename.tpl").read_text(encoding="utf-8")
        (listed,) = re.findall(r'\$subcharts := list ((?:"[a-z0-9-]+" ?)+)', tpl)
        dependencies = yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))["dependencies"]
        self.assertEqual(sorted(re.findall(r'"([^"]+)"', listed)), sorted(d["name"] for d in dependencies))

    def test_rr_4_every_claim_the_chart_can_create_is_recognised(self) -> None:
        # Complete by construction: every claim of every variant whose name follows the fullname is guarded on its
        # own, and every claim whose name does not (subcharts, the release-named stores) never refuses. A store or a
        # claim template the guard does not know fails here until it is covered.
        from test_operator_settings import VARIANTS

        variants = {**VARIANTS, "local": ["-f", "values-local.yaml"],
                    "mongodb-standalone": ["-f", "values-local.yaml", "--set", "mongodb.architecture=standalone"],
                    "kafka": ["-f", "values-local.yaml", "--set", "messageBroker.type=kafka"]}
        guarded, components = 0, set()
        for variant, args in variants.items():
            claims = rendered_claims("ph", *args)
            renamed = {c["metadata"]["name"] for c in rendered_claims("ph", *args, "--set", "fullnameOverride=zz-renamed")}
            for claim in claims:
                name = claim["metadata"]["name"]
                with self.subTest(variant=variant, claim=name):
                    self.assertEqual(self.upgrade("ph", [], [], [claim]).returncode, 0, "an unchanged upgrade was refused")
                    out = self.upgrade("ph", [], [], [claim], "--set", "fullnameOverride=zz-renamed")
                    if name in renamed:
                        self.assertEqual(out.returncode, 0, "a claim whose name a rename keeps was taken for a rename")
                    else:
                        self.assertNotEqual(out.returncode, 0, "the rename was let through")
                        self.assertIn('"ph-pipeshub-ai"', out.stderr)
                        guarded += 1
                        components.add(claim["metadata"].get("labels", {}).get("app.kubernetes.io/component", ""))
        self.assertTrue({"", "arango", "etcd", "neo4j", "qdrant", "kafka", "zookeeper"} <= components, components)
        self.assertGreater(guarded, 7)

    def test_rr_4_a_release_named_like_a_store_is_not_refused(self) -> None:
        # The Mongo StatefulSet of release "mongodb-qdrant" is named "mongodb-qdrant"; the role is the label.
        deps, stss, pvcs = self.mongo_named
        self.assertTrue(any(s["metadata"]["name"] == "mongodb-qdrant" for s in stss))
        self.assertEqual(self.upgrade("mongodb-qdrant", deps, stss, pvcs).returncode, 0)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class RenameNotes(unittest.TestCase):
    """RR-5: allowRename survives `--reuse-values`, so the release is told to turn it off again."""

    def template(self, *args: str) -> str:
        return subprocess.run(["helm", "template", "ci", str(CHART), *BASE, *LOCAL, *args], capture_output=True, text=True,
                              timeout=120, check=True).stdout

    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", "."], cwd=CHART, check=True, capture_output=True, timeout=120)

    def notes(self, *args: str) -> str:
        """NOTES.txt rendered with the same values and context as `helm install`, through `helm template`.

        `helm template` prints no NOTES, and `helm install --dry-run=client` still asks the cluster on helm 3.16 (the CI
        pin), so a copy of the chart gets one more template: a ConfigMap holding NOTES.txt rendered by `tpl`."""
        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / CHART.name
            shutil.copytree(CHART, chart, symlinks=True)
            shutil.copyfile(CHART / "templates" / "NOTES.txt", chart / "zz-test-notes.txt")  # .Files cannot read templates/
            (chart / "templates" / "zz-test-notes.yaml").write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: zz-test-notes\n"
                'data:\n  notes: {{ tpl (.Files.Get "zz-test-notes.txt") . | toJson }}\n', encoding="utf-8")
            # An explicit namespace: helm template otherwise takes the kube context's, and the NOTES command prints it.
            out = subprocess.run(["helm", "template", "ci", str(chart), "--namespace", "default", "--show-only",
                                  "templates/zz-test-notes.yaml", *BASE, *LOCAL, *args], capture_output=True, text=True, timeout=120, check=False)
            self.assertEqual(out.returncode, 0, out.stderr)
            return yaml.safe_load(out.stdout)["data"]["notes"]

    def test_rr_5_notes_say_to_set_allow_rename_back_to_false(self) -> None:
        notes = self.notes("--set", "allowRename=true")
        for text in ("allowRename", "--reuse-values", "allowRename=false"):
            self.assertIn(text, notes)
        # The reset command runs as printed: it names this release, its namespace and a chart argument.
        self.assertIn("helm upgrade ci <chart> --namespace default --reuse-values --set allowRename=false", notes)
        # <chart> must be the chart being upgraded with: an older chart has no guard, so a reset with it leaves it off.
        self.assertIn("chart and version you are upgrading with", notes)
        self.assertNotIn("installed from", notes)

    def test_rr_5_notes_stay_quiet_by_default(self) -> None:
        notes = self.notes()
        self.assertTrue(notes.strip(), "NOTES.txt rendered empty")
        self.assertNotIn("allowRename", notes)

    def test_rr_5_values_comments_state_the_limits(self) -> None:
        values = (CHART / "values.yaml").read_text(encoding="utf-8")
        self.assertIn("--reuse-values", values)
        self.assertIn("mongodb.fullnameOverride", values)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class RenameWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", "."], cwd=CHART, check=True, capture_output=True, timeout=120)

    def template(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["helm", "template", "ci", str(CHART), *BASE, *LOCAL, *args], capture_output=True, text=True,
                              timeout=120)

    def test_rr_3_the_deployment_runs_the_check(self) -> None:
        self.assertIn('include "pipeshub-ai.renameCheck" .',
                      (CHART / "templates" / "deployment.yaml").read_text(encoding="utf-8"))

    def test_rr_4_kind_smoke_asserts_the_live_refusal(self) -> None:
        # The lookup path needs an API server; kind_smoke.sh (the ci:e2e job) is where it runs. Pin that the step stays.
        script = (CHART.parent / "tests" / "kind_smoke.sh").read_text(encoding="utf-8")
        self.assertIn("rename_refused() {", script)
        self.assertRegex(script, r"(?m)^rename_refused$")
        body = script.split("rename_refused() {", 1)[1].split("\n}\n", 1)[0]
        for text in ("--dry-run=server", "fullnameOverride=", "allowRename=true"):
            self.assertIn(text, body)

    def test_rr_3_fresh_install_and_upgrade_renders_pass_without_a_cluster(self) -> None:
        for args in ([], ["--is-upgrade"], ["--is-upgrade", "--set", "allowRename=true"],
                     ["--is-upgrade", "--set", "fullnameOverride=renamed"]):
            with self.subTest(args=args):
                out = self.template(*args)
                self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
    unittest.main()
