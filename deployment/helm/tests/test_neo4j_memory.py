"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'  (needs helm on PATH; check_chart.sh runs it)

Neo4j's memory is derived from the container's limit by one wrapper script (deployment/docker-compose/neo4j/memory-entrypoint.sh), the
same one Compose mounts. The chart renders it into a ConfigMap, starts Neo4j through it, and refuses a release with no Neo4j
memory limit (a pod without one cannot be sized and is killed by the node).
"""

import re
import subprocess
import unittest
from pathlib import Path
from typing import Any

import yaml
from test_node_logging import CHART

REPO = Path(__file__).resolve().parents[3]
SOURCE = REPO / "deployment" / "docker-compose" / "neo4j" / "memory-entrypoint.sh"
BASE = [
    "--set", "secretKey=ci", "--set", "mongodb.auth.rootPassword=ci", "--set", "redis.auth.password=ci",
    "--set", "neo4j.auth.password=ci", "--set", "qdrant.apiKey=ci", "--set", "mongodb.auth.usernames[0]=p",
    "--set", "mongodb.auth.passwords[0]=p", "--set", "mongodb.auth.databases[0]=p", "-f", "values-local.yaml",
]


def render(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", "template", "ci", ".", *BASE, *args], cwd=CHART, capture_output=True, text=True, timeout=120, check=False)


def docs(proc: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    assert proc.returncode == 0, proc.stderr
    return [d for d in yaml.safe_load_all(proc.stdout) if d]


class Neo4jMemory(unittest.TestCase):
    def test_the_chart_copy_of_the_wrapper_is_the_one_compose_mounts(self) -> None:
        self.assertEqual((Path(CHART) / "files" / "neo4j-memory-entrypoint.sh").read_bytes(), SOURCE.read_bytes())

    def test_a_release_without_a_neo4j_memory_limit_is_refused(self) -> None:
        for args in (["--set", "neo4j.resources.limits.memory="], ["--set", "neo4j.resources=null"], ["--set", "neo4j.resources.limits=null"]):
            proc = render(*args)
            self.assertNotEqual(proc.returncode, 0, args)
            self.assertIn("neo4j.resources.limits.memory is required", proc.stderr, args)

    def test_with_a_limit_neo4j_starts_through_the_wrapper_with_the_script_in_a_configmap(self) -> None:
        rendered = docs(render("--set-string", "neo4j.resources.limits.memory=4Gi"))
        sts = next(d for d in rendered if d["kind"] == "StatefulSet" and d["metadata"]["name"].endswith("-neo4j"))
        container = next(c for c in sts["spec"]["template"]["spec"]["containers"] if c["name"] == "neo4j")
        self.assertEqual(container["command"], ["tini", "-g", "--", "/pipeshub/memory-entrypoint.sh"])
        self.assertEqual(container["args"], ["neo4j"])
        self.assertEqual(container["resources"]["limits"]["memory"], "4Gi")
        mount = next(m for m in container["volumeMounts"] if m["mountPath"] == "/pipeshub")
        volume = next(v for v in sts["spec"]["template"]["spec"]["volumes"] if v["name"] == mount["name"])
        self.assertEqual(volume["configMap"]["defaultMode"], 0o555)
        config = next(d for d in rendered if d["kind"] == "ConfigMap" and d["metadata"]["name"] == volume["configMap"]["name"])
        self.assertEqual(config["data"]["memory-entrypoint.sh"], SOURCE.read_text(encoding="utf-8"))

    def test_no_size_is_computed_in_the_template(self) -> None:
        env = {e["name"] for d in docs(render()) if d["kind"] == "StatefulSet" for c in d["spec"]["template"]["spec"]["containers"] for e in c.get("env", [])}
        for name in ("NEO4J_server_memory_heap_max__size", "NEO4J_server_memory_heap_initial__size", "NEO4J_server_memory_pagecache_size"):
            self.assertNotIn(name, env)

    def test_the_size_pattern_is_the_wrappers_and_the_typed_references(self) -> None:
        """One accepted spelling of a Neo4j size in the chart, the wrapper and budget.py (the template cannot call either)."""
        chart = (Path(CHART) / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
        in_chart = re.search(r'define "pipeshub-ai.neo4jSizePattern" -}}(.*?)\n?{{- end', chart, re.S)
        in_sh = re.search(r"^SIZE_PATTERN='(.*)'$", SOURCE.read_text(encoding="utf-8"), re.M)
        in_py = re.search(r'^SIZE_PATTERN = r"(.*)"$', (REPO / "backend/python/tests/support/store_memory/budget.py").read_text(encoding="utf-8"), re.M)
        self.assertTrue(in_chart and in_sh and in_py)
        self.assertEqual(in_chart.group(1).strip(), in_sh.group(1))
        self.assertEqual(in_sh.group(1), in_py.group(1))

    def test_every_size_neo4j_accepts_renders_and_a_typo_is_refused_at_render_time(self) -> None:
        for good in ("2g", "2G", "2GiB", "2gb", "1536m", "512MiB", "2097152k", "2147483648", "2147483648B", "1t", "1.5g", "0.5GiB", "1.25m"):
            for name in ("NEO4J_server_memory_heap_max__size", "NEO4J_dbms_memory_pagecache_size", "NEO4J_server_memory_heap_initial__size"):
                proc = render("--set-string", f"neo4j.env.{name}={good}")
                self.assertEqual(proc.returncode, 0, f"{name}={good}: {proc.stderr}")
        for bad in ("3e9", "3E+9", "1E19", "lots", "-1g", "1.5", "1.1234567g", ".5g", "2 g", "18014398509481985g", "2gi"):
            proc = render("--set-string", f"neo4j.env.NEO4J_server_memory_heap_initial__size={bad}")
            self.assertNotEqual(proc.returncode, 0, bad)
            self.assertIn("is not a size Neo4j accepts", proc.stderr, bad)

    def test_a_limit_that_is_not_a_quantity_is_refused_at_render_time(self) -> None:
        for good in ("4Gi", "4096Mi", "4300M", "4.3G", "4294967296", "4.3e9", "8Gi"):
            self.assertEqual(render("--set-string", f"neo4j.resources.limits.memory={good}").returncode, 0, good)
        for bad in ("-8Gi", "8e3Gi", "lots", "4 Gi", "4gi"):
            proc = render("--set-string", f"neo4j.resources.limits.memory={bad}")
            self.assertNotEqual(proc.returncode, 0, bad)
            self.assertIn("is not a memory quantity", proc.stderr, bad)

    def test_a_limit_below_the_smallest_the_wrapper_accepts_is_refused_at_render_time(self) -> None:
        for small in ("1Gi", "3976Mi", "3.8Gi", "1000", "3e9", "3G", "4G", "4096M", "4000m", "4096000m", "2048m"):
            proc = render("--set-string", f"neo4j.resources.limits.memory={small}")
            self.assertNotEqual(proc.returncode, 0, small)
            self.assertIn("Neo4j needs", proc.stderr, small)
        for fine in ("3977Mi", "4000Mi", "4Gi", "4300M", "5e9", "8589934592", "4294967296000m", "4.3e9"):
            self.assertEqual(render("--set-string", f"neo4j.resources.limits.memory={fine}").returncode, 0, fine)

    def test_a_pinned_heap_below_the_smallest_limit_renders_because_the_wrapper_only_warns(self) -> None:
        """An operator who pinned the heap chose the split; the wrapper warns below the derived minimum and so does not refuse."""
        for name in ("NEO4J_server_memory_heap_max__size", "NEO4J_dbms_memory_heap_max__size"):
            proc = render("--set-string", "neo4j.resources.limits.memory=3Gi", "--set-string", f"neo4j.env.{name}=1g")
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotEqual(render("--set-string", "neo4j.resources.limits.memory=3Gi").returncode, 0)

    def test_the_charts_smallest_limit_is_the_budgets(self) -> None:
        chart = (Path(CHART) / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
        in_chart = int(re.search(r"\$minMiB := (\d+)", chart).group(1))
        # the wrapper's own dry run is the authority (8 or more CPUs: the worst case); the chart must say the same number
        import subprocess as sp
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "memory.max").write_text(str(6144 * 1048576))
            out = sp.run(["/bin/sh", str(SOURCE)], capture_output=True, text=True, check=False,
                         env={"PATH": "/usr/bin:/bin", "PIPESHUB_NEO4J_MEMORY_DRY_RUN": "1", "PIPESHUB_CGROUP_ROOT": d, "PIPESHUB_PROC_CGROUP": d + "/none", "PIPESHUB_NPROC": "8"}).stdout
        self.assertEqual(in_chart, int(re.search(r"^l_min=(\d+)", out, re.M).group(1)))

    def test_cap_pool_and_direct_memory_values_are_checked_at_render_time(self) -> None:
        for name, value in (("NEO4J_db_memory_transaction_max", "lots"), ("NEO4J_dbms_memory_transaction_total_max", "3e9")):
            proc = render("--set-string", f"neo4j.env.{name}={value}")
            self.assertNotEqual(proc.returncode, 0, name)
            self.assertIn("is not a size Neo4j accepts", proc.stderr, name)
        for value in ("-XX:MaxDirectMemorySize=lots", "-XX:MaxDirectMemorySize=1.5g", "-XX:MaxDirectMemorySize=2GiB"):
            proc = render("--set-string", f"neo4j.env.NEO4J_server_jvm_additional={value}")
            self.assertNotEqual(proc.returncode, 0, value)
            self.assertIn("is not a size", proc.stderr, value)
        # a property whose VALUE mentions a heap flag is not a heap flag
        self.assertEqual(render("--set-string", "neo4j.env.NEO4J_server_jvm_additional=-Dlabel=-Xmx1g").returncode, 0)
        for name, value in (("NEO4J_db_memory_transaction_max", "200m"), ("NEO4J_server_jvm_additional", "-Dx=y -XX:MaxDirectMemorySize=256m"),
                            ("NEO4J_db_memory_transaction_max", "0"), ("NEO4J_dbms_memory_transaction_total_max", "1.5g")):
            self.assertEqual(render("--set-string", f"neo4j.env.{name}={value}").returncode, 0, name)

    def test_java_opts_is_refused_because_it_replaces_the_derived_heap(self) -> None:
        proc = render("--set-string", "neo4j.env.JAVA_OPTS=-Xmx64g")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("NEO4J_server_jvm_additional", proc.stderr)

    def test_a_heap_flag_in_the_additional_jvm_options_is_refused_because_neo4j_overrides_it(self) -> None:
        """Neo4j appends its own -Xmx/-Xms after server.jvm.additional, so such a flag is silently ignored."""
        for value in ("-Xmx64g", "-Dx=y -Xms1g", "server.jvm.additional=-Xmx2g", "-XX:MaxHeapSize=2g", "-XX:InitialHeapSize=1g", "-Dx=y\n-Xmx1g", "-Dx=y\t-Xmx1g"):
            proc = render("--set-string", f"neo4j.env.NEO4J_server_jvm_additional={value}")
            self.assertNotEqual(proc.returncode, 0, value)
            self.assertIn("NEO4J_server_memory_heap_max__size", proc.stderr, value)
        self.assertEqual(render("--set-string", "neo4j.env.NEO4J_server_jvm_additional=-Dx=y -XX:+UseStringDeduplication").returncode, 0)

    def test_an_operator_size_still_reaches_the_container(self) -> None:
        sts = next(d for d in docs(render("--set-string", "neo4j.env.NEO4J_server_memory_heap_max__size=1g")) if d.get("kind") == "StatefulSet" and "neo4j" in d["metadata"]["name"])
        container = next(c for c in sts["spec"]["template"]["spec"]["containers"] if "neo4j" in c["name"])
        env = {e["name"]: e.get("value") for e in container["env"]}
        self.assertEqual(env["NEO4J_server_memory_heap_max__size"], "1g")

    def test_a_global_transaction_pool_below_ten_mib_is_refused_at_render_time_and_zero_is_not(self) -> None:
        for bad in ("5m", "9m", "512k", "9437183"):
            proc = render("--set-string", f"neo4j.env.NEO4J_dbms_memory_transaction_total_max={bad}")
            self.assertNotEqual(proc.returncode, 0, bad)
            self.assertIn("below 10 MiB", proc.stderr, bad)
        for fine in ("0", "0B", "10m", "10MiB", "1g", "10485760"):
            self.assertEqual(render("--set-string", f"neo4j.env.NEO4J_dbms_memory_transaction_total_max={fine}").returncode, 0, fine)
        # the per-transaction cap has no such minimum
        self.assertEqual(render("--set-string", "neo4j.env.NEO4J_db_memory_transaction_max=2m").returncode, 0)

    def test_an_empty_java_opts_is_not_an_override_and_the_prefixed_direct_memory_flag_is_checked(self) -> None:
        self.assertEqual(render("--set-string", "neo4j.env.JAVA_OPTS=").returncode, 0)
        self.assertNotEqual(render("--set-string", "neo4j.env.JAVA_OPTS=-Xmx64g").returncode, 0)
        for value in ("server.jvm.additional=-XX:MaxDirectMemorySize=1.5g", "-Dx=y\nserver.jvm.additional=-XX:MaxDirectMemorySize=1.5g"):
            proc = render("--set-string", f"neo4j.env.NEO4J_server_jvm_additional={value}")
            self.assertNotEqual(proc.returncode, 0, value)
        self.assertEqual(render("--set-string", "neo4j.env.NEO4J_server_jvm_additional=server.jvm.additional=-XX:MaxDirectMemorySize=256m").returncode, 0)


if __name__ == "__main__":
    unittest.main()
