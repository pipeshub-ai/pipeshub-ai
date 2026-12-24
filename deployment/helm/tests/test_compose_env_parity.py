"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

Every variable Compose passes to the app is one the chart sets too, or a known gap listed in
compose-env-not-in-chart.txt. A new Compose variable cannot miss the chart unnoticed, and an entry the chart has
caught up with must leave the list. Vector and Qdrant variables are pinned value by value in
test_qdrant_vector_storage.py.

The parity checks read files only. The others render the chart (skipped when helm is not on PATH).
"""

import re
import shutil
import unittest
from pathlib import Path

import yaml

from test_qdrant_vector_storage import COMPOSE, container, helm, workload
from test_node_logging import CHART

KNOWN_GAPS = Path(__file__).with_name("compose-env-not-in-chart.txt")
OWNED_ELSEWHERE = ("VECTOR_", "QDRANT_")
SLOW_QUERY = {
    "DB_SLOW_QUERY_MS": "logging.slowQuery.ms",
    "DB_SLOW_QUERY_LEVEL": "logging.slowQuery.level",
    "DB_SLOW_QUERY_STATEMENT": "logging.slowQuery.statement",
    "DB_SLOW_QUERY_PARAMETERS": "logging.slowQuery.parameters",
}


def compose_app_names() -> set[str]:
    env = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["pipeshub-ai"]["environment"]
    names = {entry.split("=", 1)[0] for entry in env} if isinstance(env, list) else set(env)
    return {n for n in names if not n.startswith(OWNED_ELSEWHERE)}


def chart_sets(name: str, templates: str) -> bool:
    # An env entry (`name: X`) or a key of a name-to-value dict (`"X" $value`); a comment does not count.
    return re.search(r'(?:name:\s*|")' + re.escape(name) + r"\b", templates) is not None


def known_gaps() -> set[str]:
    lines = KNOWN_GAPS.read_text(encoding="utf-8").splitlines()
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


class ComposeEnvParityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.templates = "\n".join(
            p.read_text(encoding="utf-8") for p in sorted((CHART / "templates").rglob("*")) if p.is_file()
        )
        cls.compose = compose_app_names()

    def test_every_compose_app_variable_is_set_by_the_chart_or_a_known_gap(self) -> None:
        missing = {n for n in self.compose if not chart_sets(n, self.templates)} - known_gaps()
        self.assertEqual(sorted(missing), [], "pass these from the chart, as Compose does")

    def test_a_known_gap_the_chart_now_sets_leaves_the_list(self) -> None:
        caught_up = {n for n in known_gaps() if chart_sets(n, self.templates)}
        self.assertEqual(sorted(caught_up), [], f"remove these from {KNOWN_GAPS.name}")

    def test_a_known_gap_compose_no_longer_passes_leaves_the_list(self) -> None:
        self.assertEqual(sorted(known_gaps() - self.compose), [], f"remove these from {KNOWN_GAPS.name}")


@unittest.skipUnless(shutil.which("helm"), "helm not on PATH")
class SlowQueryEnvTest(unittest.TestCase):
    def test_empty_values_leave_the_variables_unset(self) -> None:
        env = {e["name"] for e in container(workload(helm(), "ci-pipeshub-ai"), "pipeshub-ai").get("env", [])}
        self.assertFalse(env & set(SLOW_QUERY))

    def test_each_value_reaches_the_app(self) -> None:
        # A 0 from a values file turns the records off: it is a setting, not an empty value.
        args = ["--set", "logging.slowQuery.ms=0", "--set-string", "logging.slowQuery.level=INFO",
                "--set-string", "logging.slowQuery.statement=off", "--set", "logging.slowQuery.parameters=true"]
        env = {e["name"]: e.get("value") for e in
               container(workload(helm(*args), "ci-pipeshub-ai"), "pipeshub-ai")["env"]}
        self.assertEqual({n: env.get(n) for n in SLOW_QUERY}, {
            "DB_SLOW_QUERY_MS": "0", "DB_SLOW_QUERY_LEVEL": "INFO",
            "DB_SLOW_QUERY_STATEMENT": "off", "DB_SLOW_QUERY_PARAMETERS": "true",
        })


@unittest.skipUnless(shutil.which("helm"), "helm not on PATH")
class OptionalEnvTest(unittest.TestCase):
    NAMES = {"HIDE_EMAIL", "JANITOR_ORG_PURGE_DRY_RUN", "QUERY_MAX_TURNS_PER_WORKER", "SEARCH_CONTAINER_FILTER",
             "RERANKER_URL", "RERANKER_MODEL", "RERANKER_WIRE_FORMAT", "RERANKER_API_KEY"}

    def env(self, *args: str) -> dict[str, dict]:
        entries = container(workload(helm(*args), "ci-pipeshub-ai"), "pipeshub-ai").get("env", [])
        return {e["name"]: e for e in entries if e["name"] in self.NAMES}

    def test_empty_values_leave_the_variables_unset(self) -> None:
        self.assertEqual(self.env(), {})

    def test_each_value_reaches_the_app_and_the_key_comes_from_its_secret(self) -> None:
        env = self.env(
            "--set", "config.hideEmail=true", "--set", "config.janitorOrgPurgeDryRun=false",
            "--set", "config.queryMaxTurnsPerWorker=0", "--set-string", "config.searchContainerFilter=on",
            "--set", "reranker.url=https://r.example/rerank,reranker.model=m,reranker.wireFormat=voyage",
            "--set", "reranker.apiKeySecret.name=my-reranker")
        self.assertEqual({n: e.get("value") for n, e in env.items() if n != "RERANKER_API_KEY"}, {
            "HIDE_EMAIL": "true", "JANITOR_ORG_PURGE_DRY_RUN": "false", "QUERY_MAX_TURNS_PER_WORKER": "0",
            "SEARCH_CONTAINER_FILTER": "on", "RERANKER_URL": "https://r.example/rerank", "RERANKER_MODEL": "m",
            "RERANKER_WIRE_FORMAT": "voyage",
        })
        self.assertEqual(env["RERANKER_API_KEY"]["valueFrom"]["secretKeyRef"], {"name": "my-reranker", "key": "api-key"})

    def test_a_bare_on_in_a_values_file_turns_the_container_filter_on(self) -> None:
        self.assertEqual(self.env("--set", "config.searchContainerFilter=true")["SEARCH_CONTAINER_FILTER"]["value"], "on")
