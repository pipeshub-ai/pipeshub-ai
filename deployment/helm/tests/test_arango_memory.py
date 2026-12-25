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


COMPOSE_FILES = sorted((REPO / "deployment").rglob("docker-compose*.yml"))


class _Loader(yaml.SafeLoader):
    """Compose's `!reset` and `!override` tags are read as plain values."""


_Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


class ArangoMemory(unittest.TestCase):
    def test_every_compose_file_that_limits_arangodb_gives_it_that_limit(self) -> None:
        """The CI graph stack ran arangodb in 4G with no override: it sized itself for a 16 GB host and was killed at 4G."""
        seen = []
        for path in COMPOSE_FILES:
            where = path.relative_to(REPO / "deployment")
            for name, service in ((yaml.load(path.read_text(), Loader=_Loader) or {}).get("services") or {}).items():
                if not str((service or {}).get("image", "")).startswith("arangodb"):
                    continue
                if (service.get("entrypoint") or [""])[0] == "arangosh":
                    continue        # a container that runs the shell once (arango-users), not a server
                seen.append(f"{path.name}:{name}")
                env = [str(e) for e in service.get("environment") or [] if str(e).startswith("ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY=")]
                limit = ((service.get("deploy") or {}).get("resources") or {}).get("limits", {}).get("memory") or service.get("mem_limit")
                if limit is None:
                    self.assertEqual(env, [], f"{where}:{name}: no limit, so let ArangoDB detect its memory")
                    continue
                self.assertEqual(env, [f"ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY={limit}"], f"{where}:{name}")
                self.assertRegex(str(limit), r"^[0-9]+[KMGT]?$", f"{where}:{name}: ArangoDB reads the override as an integer with a unit; 4.5G is an exception at start")
        for expected in ("docker-compose.prod-legacy.yml:arango", "docker-compose.yml:arango", "docker-compose.integration.graph-db.yml:arango-graph-it",
                         "docker-compose.integration.arango.yml:arango", "docker-compose.dev.arango.yml:arango"):
            self.assertIn(expected, seen)

    def test_compose_gives_arango_the_limit_of_its_container(self) -> None:
        service = yaml.safe_load(COMPOSE.read_text())["services"]["arango"]
        env = [e for e in service["environment"] if str(e).startswith("ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY=")]
        self.assertEqual(env, ["ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY=4G"])
        self.assertEqual(service["deploy"]["resources"]["limits"]["memory"], "4G")  # the same literal: they cannot differ. A variable would let a decimal (4.5G) through that ArangoDB cannot read.

    @staticmethod
    def _arango_container(*args: str) -> dict:
        rendered = docs(render("--set", "arango.enabled=true", "--set", "arango.auth.rootPassword=ci", *args))
        deployment = next(d for d in rendered if d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("-arango"))
        return deployment["spec"]["template"]["spec"]["containers"][0]

    def test_the_chart_gives_arango_its_memory_limit_from_the_pod(self) -> None:
        for args in ([], ["--set", "arango.resources.limits.memory=6Gi"]):
            container = self._arango_container(*args)
            env = {e["name"]: e for e in container["env"]}
            self.assertEqual(
                env["ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY"]["valueFrom"]["resourceFieldRef"],
                {"containerName": container["name"], "resource": "limits.memory"},
            )
            self.assertIn("memory", container["resources"]["limits"])
        self.assertEqual(self._arango_container("--set", "arango.resources.limits.memory=6Gi")["resources"]["limits"]["memory"], "6Gi")

    def test_the_chart_leaves_the_override_unset_without_a_memory_limit(self) -> None:
        """Without a limit, limits.memory reads the node's allocatable memory, not a size meant for ArangoDB."""
        for args in (["--set", "arango.resources.limits.memory=null"], ["--set", "arango.resources.limits=null"], ["--set", "arango.resources=null"]):
            names = [e["name"] for e in self._arango_container(*args)["env"]]
            self.assertNotIn("ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY", names, args)

if __name__ == "__main__":
    unittest.main()
