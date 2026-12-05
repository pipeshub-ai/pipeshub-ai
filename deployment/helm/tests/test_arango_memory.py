"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'  (needs helm on PATH)

ArangoDB reports and sizes itself from the HOST's memory inside a container. The app derives its per-statement budget
(the chunk of the unreadable-caller list) from what the server reports, so Compose and the chart must give the server its
container's own limit.
"""

import unittest
from pathlib import Path

import yaml
from test_neo4j_memory import REPO, docs, render

COMPOSE = REPO / "deployment" / "docker-compose" / "docker-compose.yml"


SHIPPED_FILES = sorted((REPO / "deployment" / "docker-compose").glob("docker-compose*.yml"))
NOT_SHIPPED = {"docker-compose.integration.graph-db.yml", "docker-compose.integration.arango.yml"}  # throwaway test stacks


class _Loader(yaml.SafeLoader):
    """Compose's `!reset` and `!override` tags are read as plain values."""


_Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


class ArangoMemory(unittest.TestCase):
    def test_every_shipped_compose_file_that_runs_arangodb_gives_it_the_limit_of_its_container(self) -> None:
        """docker-compose.prod-legacy.yml ran arangodb with a 4G limit and no override."""
        seen = []
        for path in SHIPPED_FILES:
            if path.name in NOT_SHIPPED:
                continue
            for name, service in ((yaml.load(path.read_text(), Loader=_Loader) or {}).get("services") or {}).items():
                if not str((service or {}).get("image", "")).startswith("arangodb"):
                    continue
                seen.append(f"{path.name}:{name}")
                env = [str(e) for e in service.get("environment") or [] if str(e).startswith("ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY=")]
                limit = service["deploy"]["resources"]["limits"]["memory"]
                self.assertEqual(env, [f"ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY={limit}"], f"{path.name}:{name}")
                self.assertRegex(limit, r"^[0-9]+[KMGT]?$", f"{path.name}:{name}: ArangoDB reads the override as an integer with a unit; 4.5G is an exception at start")
        self.assertIn("docker-compose.prod-legacy.yml:arango", seen)
        self.assertIn("docker-compose.yml:arango", seen)

    def test_compose_gives_arango_the_limit_of_its_container(self) -> None:
        service = yaml.safe_load(COMPOSE.read_text())["services"]["arango"]
        env = [e for e in service["environment"] if str(e).startswith("ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY=")]
        self.assertEqual(env, ["ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY=4G"])
        self.assertEqual(service["deploy"]["resources"]["limits"]["memory"], "4G")  # the same literal: they cannot differ. A variable would let a decimal (4.5G) through that ArangoDB cannot read.

    def test_the_chart_gives_arango_its_memory_limit_from_the_pod(self) -> None:
        deployment = next(d for d in docs(render("--set", "arango.enabled=true", "--set", "arango.auth.rootPassword=ci")) if d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("-arango"))
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e for e in container["env"]}
        self.assertEqual(
            env["ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY"]["valueFrom"]["resourceFieldRef"],
            {"containerName": container["name"], "resource": "limits.memory"},
        )
        self.assertIn("memory", container["resources"]["limits"])


if __name__ == "__main__":
    unittest.main()
