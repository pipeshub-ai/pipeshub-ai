"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

An upgrade that renames the release (fullnameOverride, nameOverride, chart name) is refused, because the stores'
StatefulSets and PVCs would be recreated empty under new names.

- RR-1: the decision (`pipeshub-ai.renameCheck.olds` and `.fail`, driven through a scratch chart since `helm template`
  cannot look up cluster objects): a fresh install (nothing found) and an unchanged upgrade (installed names equal this
  render's) pass; a renamed upgrade fails naming the old and new prefix, and how to proceed.
- RR-2: `allowRename=true` lets a renamed upgrade through (the check is not rendered at all).
- RR-3: the real chart wires the check into its always-rendered Deployment, and renders (a no-op, as lookup returns
  nothing) as a fresh install and as an upgrade, with and without allowRename.
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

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
            '{{- include "pipeshub-ai.renameCheck.fail" (dict "olds" $olds "fullname" .Values.fullname "release" "rel") }}\n'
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
        for text in ('"old-app"', f'"{FULLNAME}"', "allowRename=true", "fullnameOverride"):
            self.assertIn(text, out.stderr)

    def test_rr_1_one_renamed_store_alone_fails(self) -> None:
        found = [{"name": FULLNAME, "role": "app"}, {"name": "old-app-zookeeper", "role": "zookeeper"}]
        out = self.render(found)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn('"old-app"', out.stderr)

    def test_rr_2_allow_rename_lets_a_renamed_upgrade_through(self) -> None:
        self.assertEqual(self.render([{"name": "old-app", "role": "app"}], allow=True).returncode, 0)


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

    def test_rr_3_fresh_install_and_upgrade_renders_pass_without_a_cluster(self) -> None:
        for args in ([], ["--is-upgrade"], ["--is-upgrade", "--set", "allowRename=true"],
                     ["--is-upgrade", "--set", "fullnameOverride=renamed"]):
            with self.subTest(args=args):
                out = self.template(*args)
                self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
    unittest.main()
