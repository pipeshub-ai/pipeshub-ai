"""chart_config_gate.py without Trivy or helm: findings from a Trivy-shaped report against exception lines.

    python3 -I -m unittest discover -s scripts/security -p 'test_chart_config_gate.py'
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chart_config_gate as gate  # noqa: E402


def misconfig(check: str, severity: str, message: str, status: str = "FAIL") -> dict:
    return {"ID": check, "Severity": severity, "Message": message, "Status": status}


def report(*results: tuple[str, list[dict]]) -> dict:
    return {"Results": [{"Target": f"manifests/{target}", "Misconfigurations": m} for target, m in results]}


ROOT_FS = "Container 'neo4j' of StatefulSet 'pipeshub-ai-neo4j' should set 'securityContext.readOnlyRootFilesystem' to true"
NEO4J = ("StatefulSet_pipeshub-ai-neo4j.yaml", [misconfig("KSV-0014", "HIGH", ROOT_FS)])
ACCEPTED = ["# reviewed", "", "KSV-0014 StatefulSet/pipeshub-ai-neo4j/neo4j entrypoint writes conf"]


class CheckTest(unittest.TestCase):
    def test_a_listed_finding_passes(self) -> None:
        self.assertEqual(gate.check(report(NEO4J), ACCEPTED), [])

    def test_an_unlisted_high_finding_fails(self) -> None:
        problems = gate.check(report(NEO4J), [])
        self.assertEqual(len(problems), 1)
        self.assertIn("KSV-0014 StatefulSet/pipeshub-ai-neo4j/neo4j", problems[0])

    def test_a_critical_finding_without_a_container_is_keyed_by_resource(self) -> None:
        cm = ("ConfigMap_scripts.yaml", [misconfig("KSV-0109", "CRITICAL", "ConfigMap 'scripts' stores secrets")])
        self.assertIn("CRITICAL KSV-0109 ConfigMap/scripts", gate.check(report(cm), [])[0])
        self.assertEqual(gate.check(report(cm), ["KSV-0109 ConfigMap/scripts reviewed: not a secret"]), [])

    def test_medium_and_passing_checks_are_not_gated(self) -> None:
        r = report(("Deployment_app.yaml", [misconfig("KSV-0011", "MEDIUM", "x"), misconfig("KSV-0017", "HIGH", "y", "PASS")]))
        self.assertEqual(gate.check(r, []), [])

    def test_a_new_container_in_an_accepted_pod_is_not_covered(self) -> None:
        sidecar = ROOT_FS.replace("Container 'neo4j'", "Container 'backup'")
        r = report(("StatefulSet_pipeshub-ai-neo4j.yaml", [misconfig("KSV-0014", "HIGH", ROOT_FS),
                                                             misconfig("KSV-0014", "HIGH", sidecar)]))
        problems = gate.check(r, ACCEPTED)
        self.assertEqual(len(problems), 1)
        self.assertIn("pipeshub-ai-neo4j/backup", problems[0])

    def test_a_stale_exception_fails(self) -> None:
        problems = gate.check(report(), ACCEPTED)
        self.assertEqual(len(problems), 1)
        self.assertIn("stale exception KSV-0014 StatefulSet/pipeshub-ai-neo4j/neo4j", problems[0])

    def test_an_exception_needs_a_justification_and_a_resource_path(self) -> None:
        _, errors = gate.parse_exceptions(["KSV-0014 StatefulSet/x", "KSV-0014 nopath because", "A B/c why", "A B/c again"])
        self.assertEqual(len(errors), 3)
        self.assertIn("want", errors[0])
        self.assertIn("is not <Kind>/<name>", errors[1])
        self.assertIn("listed twice", errors[2])

    def test_the_reviewed_file_parses(self) -> None:
        files = sorted((Path(__file__).resolve().parent / "chart-exceptions").glob("*.txt"))
        self.assertTrue(files)
        for path in files:
            accepted, errors = gate.parse_exceptions(path.read_text(encoding="utf-8").splitlines())
            self.assertEqual(errors, [], path.name)
            self.assertTrue(accepted, path.name)


class MainTest(unittest.TestCase):
    def run_check(self, rep: dict, lines: list[str]) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            rp, ep = Path(tmp, "r.json"), Path(tmp, "e.txt")
            rp.write_text(json.dumps(rep))
            ep.write_text("\n".join(lines))
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                return gate.main(["check", str(rp), "--exceptions", str(ep)])

    def test_exit_status(self) -> None:
        self.assertEqual(self.run_check(report(NEO4J), ACCEPTED), 0)
        self.assertEqual(self.run_check(report(NEO4J), []), 1)

    def test_split_names_each_manifest_by_kind_and_name(self) -> None:
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest("PyYAML not installed")
        with tempfile.TemporaryDirectory() as tmp:
            rendered = Path(tmp, "r.yaml")
            rendered.write_text("---\n# Source: x\nkind: Service\nmetadata: {name: a}\n---\nkind: StatefulSet\n"
                                "metadata: {name: a}\n---\n\n")
            out = Path(tmp, "m")
            self.assertEqual(gate.split(rendered, out), 2)
            self.assertEqual(sorted(p.name for p in out.iterdir()), ["Service_a.yaml", "StatefulSet_a.yaml"])
            # Trivy's Target for that file maps back to the resource the exception names.
            found = gate.findings(report(("StatefulSet_a.yaml", [misconfig("KSV-0014", "HIGH", "Container 'c' of x")])))
            self.assertEqual(found[0].resource, "StatefulSet/a/c")


if __name__ == "__main__":
    unittest.main()
