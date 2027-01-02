"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

Every variable Compose passes to the app is one the chart sets too, or a known gap listed in
compose-env-not-in-chart.txt. A new Compose variable cannot miss the chart unnoticed, and an entry the chart has
caught up with must leave the list. Vector and Qdrant variables are pinned value by value in
test_qdrant_vector_storage.py.

The parity checks read files only. The value checks render the chart (skipped when helm is not on PATH).
"""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

from test_qdrant_vector_storage import COMPOSE, container, helm, workload
from test_node_logging import CHART

CONFIG_ENV = (
    "HIDE_EMAIL", "INVITE_MAILS_PER_HOUR", "INDEX_MAX_REMOTE_IMAGES", "JANITOR_ORG_PURGE_DRY_RUN",
    "JANITOR_CONVERSATION_RECORD_REDACTION_DRY_RUN", "QUERY_MAX_TURNS_PER_WORKER", "SEARCH_CONTAINER_FILTER",
    "RERANKER_URL", "RERANKER_MODEL", "RERANKER_WIRE_FORMAT", "RERANKER_API_KEY",
    "NODEJS_WORKERS", "UPLOAD_IDLE_TIMEOUT_SECONDS", "UPLOAD_MEMORY_BUDGET_MB",
)
PDF_TABLES = {
    "PDF_TABLE_EXTRACTION": "config.pdfTables.extraction",
    "PDF_TABLE_HYBRID_SHADOW": "config.pdfTables.hybridShadow",
    "PDF_TABLE_MODEL_MAX_TABLES_PER_DOC": "config.pdfTables.maxTablesPerDoc",
    "PDF_TABLE_MODEL_TIMEOUT_S": "config.pdfTables.timeoutS",
    "PDF_TABLE_MODEL_DOC_SECONDS": "config.pdfTables.docSeconds",
    "PIPESHUB_TABLE_SPOOL_DIR": "config.pdfTables.spoolDir",
}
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
    # An env entry (`name: X`) or a key of a name-to-value dict (`"X" $value`). A comment does not count, and neither
    # does a member of `list "X" "Y"`: a template that only compares or refuses those names does not set them.
    templates = re.sub(r'\blist(?:\s+"[^"]*")+', "", templates)
    return re.search(r'(?:name:\s*|")' + re.escape(name) + r"\b", templates) is not None


def known_gaps() -> set[str]:
    lines = KNOWN_GAPS.read_text(encoding="utf-8").splitlines()
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


class ChartSetsTest(unittest.TestCase):
    def test_only_an_env_entry_or_a_dict_key_counts(self) -> None:
        for text, expected in (("- name: X_Y", True), ('dict "A" 1 "X_Y" $v', True), ('"X_Y" (list "A" "B")', True),
                               ('range list "A" "X_Y"', False), ('list "X_Y" "A"', False), ("reads X_Y", False)):
            with self.subTest(text=text):
                self.assertEqual(chart_sets("X_Y", text), expected)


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

def app_env(*args: str) -> list[dict]:
    return container(workload(helm(*args), "ci-pipeshub-ai"), "pipeshub-ai")["env"]


def entries(env: list[dict], name: str) -> list[dict]:
    return [e for e in env if e["name"] == name]


KEY_SECRET = ("--set", "config.reranker.apiKeySecret.name=reranker", "--set", "config.reranker.apiKeySecret.key=api-key")


@unittest.skipUnless(shutil.which("helm"), "helm not on PATH")
class PdfTablesEnvTest(unittest.TestCase):
    def test_empty_or_absent_values_leave_the_variables_unset(self) -> None:
        # `--reuse-values` renders with the values an older chart stored: the whole block is absent.
        for args in ((), ("--set", "config.pdfTables=null")):
            with self.subTest(args=args):
                self.assertFalse({e["name"] for e in app_env(*args)} & set(PDF_TABLES))

    def test_each_value_reaches_the_app_and_the_parsing_pods(self) -> None:
        # false is a setting, not an empty value.
        given = {"PDF_TABLE_HYBRID_SHADOW": "false"}
        expected = {name: given.get(name, f"v{i}") for i, name in enumerate(PDF_TABLES)}
        args = [a for name, value in expected.items()
                for a in ("--set" if name in given else "--set-string", f"{PDF_TABLES[name]}={value}")]
        rendered = helm("--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log", *args)
        for owner, name in (("ci-pipeshub-ai", "pipeshub-ai"), ("ci-pipeshub-ai-parsing", "parsing")):
            with self.subTest(owner):
                env = container(workload(rendered, owner), name)["env"]
                self.assertEqual({n: [e.get("value") for e in entries(env, n)] for n in PDF_TABLES},
                                 {n: [v] for n, v in expected.items()})

    def test_an_extraenv_entry_wins_and_is_not_repeated(self) -> None:
        env = app_env("--set", "config.pdfTables.extraction=shadow",
                      "--set", "extraEnv[0].name=PDF_TABLE_EXTRACTION", "--set", "extraEnv[0].value=evidence")
        self.assertEqual(entries(env, "PDF_TABLE_EXTRACTION"), [{"name": "PDF_TABLE_EXTRACTION", "value": "evidence"}])


@unittest.skipUnless(shutil.which("helm"), "helm not on PATH")
class ConfigEnvTest(unittest.TestCase):
    def test_empty_values_leave_the_variables_unset(self) -> None:
        self.assertFalse({e["name"] for e in app_env()} & set(CONFIG_ENV))

    def test_each_value_reaches_the_app(self) -> None:
        # false and 0 are settings, not empty values: "false" turns the purge on, 0 lifts the turn limit.
        env = app_env(
            "--set", "config.hideEmail=true", "--set", "config.janitorOrgPurgeDryRun=false",
            "--set", "config.janitorConversationRecordRedactionDryRun=false",
            "--set", "config.queryMaxTurnsPerWorker=0", "--set-string", "config.searchContainerFilter=on",
            "--set-string", "config.reranker.url=http://tei:8080/rerank", "--set-string", "config.reranker.model=m",
            "--set-string", "config.reranker.wireFormat=voyage", *KEY_SECRET,
            "--set", "config.nodejsWorkers=4", "--set", "config.inviteMailsPerHour=9000", "--set", "config.indexMaxRemoteImages=50",
            "--set", "config.uploadIdleTimeoutSeconds=90", "--set", "config.uploadMemoryBudgetMb=1024",
        )
        expected = {
            "HIDE_EMAIL": "true", "JANITOR_ORG_PURGE_DRY_RUN": "false",
            "JANITOR_CONVERSATION_RECORD_REDACTION_DRY_RUN": "false", "QUERY_MAX_TURNS_PER_WORKER": "0",
            "SEARCH_CONTAINER_FILTER": "on", "RERANKER_URL": "http://tei:8080/rerank", "RERANKER_MODEL": "m",
            "RERANKER_WIRE_FORMAT": "voyage", "NODEJS_WORKERS": "4", "INVITE_MAILS_PER_HOUR": "9000", "INDEX_MAX_REMOTE_IMAGES": "50",
            "UPLOAD_IDLE_TIMEOUT_SECONDS": "90", "UPLOAD_MEMORY_BUDGET_MB": "1024",
        }
        self.assertEqual({n: [e.get("value") for e in entries(env, n)] for n in expected},
                         {n: [v] for n, v in expected.items()})
        self.assertEqual(entries(env, "RERANKER_API_KEY"), [{
            "name": "RERANKER_API_KEY", "valueFrom": {"secretKeyRef": {"name": "reranker", "key": "api-key"}},
        }])

    def test_an_extraenv_entry_wins_and_is_not_repeated(self) -> None:
        env = app_env(
            "--set", "config.hideEmail=true", "--set-string", "config.reranker.url=https://values.example/rerank",
            *KEY_SECRET,
            "--set", "extraEnv[0].name=HIDE_EMAIL", "--set-string", "extraEnv[0].value=false",
            "--set", "extraEnv[1].name=RERANKER_URL", "--set", "extraEnv[1].value=https://extra.example/rerank",
            "--set", "extraEnv[2].name=RERANKER_API_KEY", "--set", "extraEnv[2].value=from-extra",
        )
        for name, value in (("HIDE_EMAIL", "false"), ("RERANKER_URL", "https://extra.example/rerank"),
                            ("RERANKER_API_KEY", "from-extra")):
            with self.subTest(name):
                self.assertEqual(entries(env, name), [{"name": name, "value": value}])

    def test_one_write_into_neo4j_may_last_as_long_as_with_compose(self) -> None:
        name, setting = "NEO4J_TRANSACTION_TIMEOUT", "config.neo4jTransactionTimeout"
        compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["pipeshub-ai"]["environment"]
        self.assertIn(f"{name}=${{{name}:-900}}", compose)
        for args, expected in (((), ["900"]), (("--set", f"{setting}=0"), ["0"]), (("--set-string", f"{setting}="), []),
                               (("--set", f"{setting}=null"), []),
                               (("--set", f"extraEnv[0].name={name}", "--set-string", "extraEnv[0].value=300"), ["300"])):
            with self.subTest(args):
                self.assertEqual([e.get("value") for e in entries(app_env(*args), name)], expected)

    def test_the_reranker_key_stays_out_of_the_parsing_pods(self) -> None:
        rendered = helm("--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log", *KEY_SECRET)
        docs = [d for d in yaml.safe_load_all(rendered) if d]
        holders = [d["metadata"]["name"] for d in docs if "RERANKER_API_KEY" in yaml.safe_dump(d)]
        self.assertTrue([d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-parsing")])
        self.assertEqual(holders, ["ci-pipeshub-ai"])

    def test_half_a_secret_reference_is_refused(self) -> None:
        for given, missing in (("name", "key"), ("key", "name")):
            with self.subTest(given=given):
                with self.assertRaises(subprocess.CalledProcessError) as refused:
                    helm("--set", f"config.reranker.apiKeySecret.{given}=x")
                self.assertIn(f"config.reranker.apiKeySecret.{missing} is required", refused.exception.stderr)

    def test_values_of_an_older_release_still_render(self) -> None:
        # `--reuse-values` renders the new templates with the values an older chart stored: the keys are absent.
        args = [a for key in ("hideEmail", "inviteMailsPerHour", "indexMaxRemoteImages", "janitorOrgPurgeDryRun",
                              "janitorConversationRecordRedactionDryRun", "queryMaxTurnsPerWorker",
                              "searchContainerFilter", "nodejsWorkers", "reranker")
                for a in ("--set", f"config.{key}=null")]
        self.assertFalse({e["name"] for e in app_env(*args)} & set(CONFIG_ENV))


if __name__ == "__main__":
    unittest.main()
