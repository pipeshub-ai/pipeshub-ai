"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

the code graph's scratch tables get a volume of their own, sized from the largest repository's blocks or by a
quantity, and nothing changes unless an operator asks. Every check renders the chart (skipped when helm is not on PATH).
"""

import shutil
import subprocess
import unittest

import yaml
from test_node_logging import CHART
from test_operator_settings import BASE

HELM = shutil.which("helm")


def render(*sets: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    args = ["helm", "template", "ci", ".", *BASE, "-f", "values-local.yaml", "--set", "qdrant.apiKey=ci"]
    for one in sets:
        args += ["--set-string", one[len("string:"):]] if one.startswith("string:") else ["--set", one]
    return subprocess.run(args, cwd=CHART, check=check, capture_output=True, text=True, timeout=120)


def app_pod(out: str) -> dict:
    for doc in yaml.safe_load_all(out):
        if doc and doc.get("kind") == "Deployment" and doc["metadata"]["name"].endswith("ci-pipeshub-ai"):
            return doc["spec"]["template"]["spec"]
    for doc in yaml.safe_load_all(out):                          # the first workload that has the app container
        if doc and doc.get("kind") == "Deployment" and any(c["name"] == "pipeshub-ai" for c in doc["spec"]["template"]["spec"]["containers"]):
            return doc["spec"]["template"]["spec"]
    raise AssertionError("no app deployment rendered")


def claims(out: str) -> list:
    return [d for d in yaml.safe_load_all(out) if d and d.get("kind") == "PersistentVolumeClaim"]


def scratch_volume(pod: dict) -> dict | None:
    return next((v for v in pod["volumes"] if v["name"] == "code-graph-scratch"), None)


def scratch_env(pod: dict, name: str = "CODE_GRAPH_SCRATCH_DIR") -> str | None:
    app = next(c for c in pod["containers"] if c["name"] == "pipeshub-ai")
    return next((e.get("value") for e in app["env"] if e["name"] == name), None)


@unittest.skipUnless(HELM, "helm is not installed")
class CodeGraphScratch(unittest.TestCase):
    def test_nothing_changes_by_default(self) -> None:
        pod = app_pod(render().stdout)
        self.assertIsNone(scratch_volume(pod))
        self.assertIn(scratch_env(pod), ("", None))
        self.assertIsNone(scratch_env(pod, "CODE_GRAPH_SCRATCH_LIMIT"))
        app = next(c for c in pod["containers"] if c["name"] == "pipeshub-ai")
        self.assertNotIn("code-graph-scratch", [m["name"] for m in app["volumeMounts"]])
        self.assertNotIn("PIPESHUB_DATA_DIR", [e["name"] for e in app["env"]])

    def test_blocks_size_an_ephemeral_volume_of_its_own_not_the_data_volume(self) -> None:
        for blocks, limit in (("500000", "2Gi"), ("4500000", "14Gi"), ("1", "1Gi")):
            with self.subTest(blocks=blocks):
                out = render(f"codeGraph.scratch.maxBlocks={blocks}").stdout
                pod = app_pod(out)
                volume = scratch_volume(pod)
                self.assertEqual(volume["emptyDir"]["sizeLimit"], limit)
                self.assertNotIn("persistentVolumeClaim", volume)
                self.assertEqual(scratch_env(pod), "/data/code-graph-scratch")
                # the process is told the limit the node enforces, so it admits against it (shutil.disk_usage shows the node's free space)
                self.assertEqual(scratch_env(pod, "CODE_GRAPH_SCRATCH_LIMIT"), limit)
                app = next(c for c in pod["containers"] if c["name"] == "pipeshub-ai")
                self.assertIn({"name": "code-graph-scratch", "mountPath": "/data/code-graph-scratch"}, app["volumeMounts"])
                self.assertEqual(claims(out), claims(render().stdout), "the data volume is unchanged")

    def test_the_explicit_size_is_the_limit_the_process_is_told(self) -> None:
        pod = app_pod(render("codeGraph.scratch.size=20G").stdout)
        self.assertEqual(scratch_volume(pod)["emptyDir"]["sizeLimit"], "20G")
        self.assertEqual(scratch_env(pod, "CODE_GRAPH_SCRATCH_LIMIT"), "20G")

    def test_an_explicit_size_in_any_quantity_wins(self) -> None:
        for quantity in ("20Gi", "500Mi", "1Ti", "10G", "750M", "2.5Gi", "100Ki"):
            with self.subTest(quantity=quantity):
                out = render("codeGraph.scratch.maxBlocks=500000", f"codeGraph.scratch.size={quantity}").stdout
                self.assertEqual(scratch_volume(app_pod(out))["emptyDir"]["sizeLimit"], quantity)

    def test_a_value_that_is_not_a_whole_number_of_blocks_is_refused_with_its_name(self) -> None:
        for bad in ("1.5", "-3", "abc", "10Gi"):
            with self.subTest(bad=bad):
                proc = render(f"codeGraph.scratch.maxBlocks={bad}", check=False)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("codeGraph.scratch.maxBlocks", proc.stderr)

    def test_a_block_count_is_read_as_decimal_and_only_a_number_is_accepted(self) -> None:
        out = render("string:codeGraph.scratch.maxBlocks=0800000").stdout       # a leading zero is not an octal number
        self.assertEqual(scratch_volume(app_pod(out))["emptyDir"]["sizeLimit"], "3Gi")
        for bad in ("true", "{a: 1}"):
            with self.subTest(bad=bad):
                proc = render(f"codeGraph.scratch.maxBlocks={bad}", check=False)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("codeGraph.scratch.maxBlocks", proc.stderr)

    def test_a_size_that_is_not_a_quantity_is_refused_with_its_name(self) -> None:
        for bad in ("lots", "10 Gi", "5gb", "-1Gi", "1000000K"):    # Kubernetes spells kilo with a lowercase k
            with self.subTest(bad=bad):
                proc = render(f"codeGraph.scratch.size={bad}", check=False)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("codeGraph.scratch.size", proc.stderr)


if __name__ == "__main__":
    unittest.main()
