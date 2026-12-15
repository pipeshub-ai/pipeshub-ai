"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_store_telemetry.py'  (needs helm on PATH; check_chart.sh runs it)

Every store pod the chart renders starts with its vendor's usage reporting off, and each switch can be turned back on:
Qdrant (QDRANT__TELEMETRY_DISABLED), Neo4j (dbms.usage_report.enabled, client.allow_telemetry), ArangoDB
(--server.telemetrics-api) and mongosh in every MongoDB container (forceDisableTelemetry in /etc/mongosh.conf).
Redis has no usage reporting to turn off.
"""

import re
import unittest
from typing import Any

import yaml
from test_neo4j_memory import docs, render

BUILTIN = ["--set", "mongodb.enabled=false", "--set", "mongodb.builtin.enabled=true",
           "--set", "arango.enabled=true", "--set", "arango.auth.rootPassword=ci"]
BITNAMI = ["--set", "mongodb.enabled=true", "--set", "mongodb.builtin.enabled=false"]
# The subchart's hidden members read only mongodb.hidden.extraVolumes / extraVolumeMounts.
HIDDEN = [*BITNAMI, "--set", "mongodb.hidden.enabled=true"]


def workloads(rendered: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [d for d in rendered if d["kind"] in ("Deployment", "StatefulSet", "Job", "CronJob", "DaemonSet")]


def pod_spec(workload: dict[str, Any]) -> dict[str, Any]:
    spec = workload["spec"]
    if workload["kind"] == "CronJob":
        spec = spec["jobTemplate"]["spec"]
    return spec["template"]["spec"]


def containers(rendered: list[dict[str, Any]], image: str) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
    """(workload, pod spec, container) for every container whose image matches; init containers only when they run mongosh."""
    found = []
    for w in workloads(rendered):
        spec = pod_spec(w)
        init = [c for c in spec.get("initContainers", []) if "mongosh" in str(c.get("command", "")) + str(c.get("args", ""))]
        for c in init + spec.get("containers", []):
            if re.search(image, c["image"]):
                found.append((w, spec, c))
    return found


def env(container: dict[str, Any]) -> dict[str, Any]:
    return {e["name"]: e.get("value") for e in container.get("env", [])}


class StoreTelemetry(unittest.TestCase):
    def setUp(self) -> None:
        self.bitnami = docs(render(*BITNAMI))
        self.builtin = docs(render(*BUILTIN))

    def test_qdrant_reports_nothing(self) -> None:
        found = [c for _, _, c in containers(self.bitnami, r"qdrant/qdrant") if c["name"] == "qdrant"]
        self.assertTrue(found, "no Qdrant container rendered")
        for c in found:
            self.assertEqual(env(c).get("QDRANT__TELEMETRY_DISABLED"), "true")

    def test_neo4j_reports_nothing(self) -> None:
        found = containers(self.bitnami, r"(^|/)neo4j[:@]")
        self.assertTrue(found, "no Neo4j container rendered")
        for _, _, c in found:
            self.assertEqual(env(c).get("NEO4J_dbms_usage__report_enabled"), "false")
            self.assertEqual(env(c).get("NEO4J_client_allow__telemetry"), "false")

    def test_arangodb_serves_no_telemetrics(self) -> None:
        found = containers(self.builtin, r"(^|/)arangodb[:@]")
        self.assertTrue(found, "no ArangoDB container rendered")
        for _, _, c in found:
            self.assertIn("--server.telemetrics-api=false", c.get("args", []))

    def assert_mongosh_telemetry(self, name: str, rendered: list[dict[str, Any]], disabled: bool) -> None:
        found = containers(rendered, r"(^|/)(mongo|mongodb)[:@]")
        self.assertTrue(found, f"{name}: no MongoDB container rendered")
        configmaps = {d["metadata"]["name"]: d for d in rendered if d["kind"] == "ConfigMap"}
        for w, spec, c in found:
            where = f"{name}: {w['kind']} {w['metadata']['name']} container {c['name']}"
            mount = next((m for m in c.get("volumeMounts", []) if m["mountPath"] == "/etc/mongosh.conf"), None)
            self.assertIsNotNone(mount, f"{where} has no /etc/mongosh.conf")
            volume = next(v for v in spec["volumes"] if v["name"] == mount["name"])
            config = configmaps[volume["configMap"]["name"]]["data"][mount["subPath"]]
            self.assertIs(yaml.safe_load(config)["mongosh"]["forceDisableTelemetry"], disabled, where)

    def test_every_mongodb_container_forces_mongosh_telemetry_off(self) -> None:
        for name, rendered in (("bitnami", self.bitnami), ("builtin", self.builtin)):
            self.assert_mongosh_telemetry(name, rendered, disabled=True)

    def test_hidden_mongodb_members_force_mongosh_telemetry_off(self) -> None:
        rendered = docs(render(*HIDDEN))
        self.assertTrue([w for w in workloads(rendered) if w["metadata"]["name"].endswith("-hidden")], "no hidden member rendered")
        self.assert_mongosh_telemetry("hidden", rendered, disabled=True)

    def test_each_switch_can_be_turned_back_on(self) -> None:
        rendered = docs(render(*BUILTIN, "--set-string", "qdrant.env.QDRANT__TELEMETRY_DISABLED=false",
                               "--set-string", "neo4j.env.NEO4J_dbms_usage__report_enabled=true",
                               "--set", "arango.telemetricsApi=true"))
        qdrant = next(c for _, _, c in containers(rendered, r"qdrant/qdrant") if c["name"] == "qdrant")
        self.assertEqual(env(qdrant)["QDRANT__TELEMETRY_DISABLED"], "false")
        _, _, neo4j = containers(rendered, r"(^|/)neo4j[:@]")[0]
        self.assertEqual(env(neo4j)["NEO4J_dbms_usage__report_enabled"], "true")
        _, _, arango = containers(rendered, r"(^|/)arangodb[:@]")[0]
        self.assertIn("--server.telemetrics-api=true", arango["args"])
        for name, args in (("bitnami", BITNAMI), ("builtin", BUILTIN)):
            self.assert_mongosh_telemetry(name, docs(render(*args, "--set", "mongodb.mongoshTelemetry=true")), disabled=False)

    def test_changing_mongosh_telemetry_replaces_every_long_running_mongodb_pod(self) -> None:
        """/etc/mongosh.conf is a subPath mount, which a running pod never re-reads, so the pod template must change with it."""

        def annotations(args: list[str], on: bool) -> dict[str, dict[str, str]]:
            rendered = docs(render(*args, "--set", f"mongodb.mongoshTelemetry={str(on).lower()}"))
            return {w["metadata"]["name"]: w["spec"]["template"]["metadata"].get("annotations") or {}
                    for w, _, c in containers(rendered, r"(^|/)(mongo|mongodb)[:@]")
                    if w["kind"] != "Job" and any(m["mountPath"] == "/etc/mongosh.conf" for m in c.get("volumeMounts", []))}

        for name, args in (("builtin", BUILTIN), ("hidden", HIDDEN)):
            off, on = annotations(args, False), annotations(args, True)
            self.assertTrue(off, f"{name}: no long-running MongoDB workload rendered")
            for workload in off:
                self.assertNotEqual(off[workload], on[workload], f"{name}: {workload} keeps its pods when mongoshTelemetry changes")


if __name__ == "__main__":
    unittest.main()
