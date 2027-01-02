"""Which CI checks a pull request's changed files run.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""

import ast
import json
import re
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pr_changes as pc  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
MATRIX = {name for name in pc.NAMES if name.startswith("matrix_")}
PYTHON_LEGS = MATRIX - {"matrix_storage"}
PYTHON_CHECKS = {"python_unit", "codeql_python"}


def runs(*paths: str) -> set[str]:
    return set(pc.decide(list(paths)))


def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _example(glob: str) -> str:
    """A path the glob matches: each wildcard replaced by a plausible name."""
    path = glob.replace("**/", "deep/er/").replace("**", "deep/file.py").replace("*", "x")
    return path.replace("?", "x")


class TestGlobs(unittest.TestCase):
    def test_a_single_star_stays_inside_one_directory(self) -> None:
        self.assertTrue(pc.matches("backend/python/tests/integration/conftest.py", ["backend/python/tests/integration/*.py"]))
        self.assertFalse(pc.matches("backend/python/tests/integration/kv/test_a.py", ["backend/python/tests/integration/*.py"]))

    def test_a_double_star_spans_directories_or_none(self) -> None:
        self.assertTrue(pc.matches("README.md", ["**/*.md"]))
        self.assertTrue(pc.matches("frontend/app/a/b.md", ["**/*.md"]))
        self.assertTrue(pc.matches("frontend/app/a/b.tsx", ["frontend/**"]))
        self.assertFalse(pc.matches("frontendx/a.tsx", ["frontend/**"]))


class TestDecisions(unittest.TestCase):
    def test_a_docs_only_change_runs_nothing(self) -> None:
        self.assertEqual(runs("changelog/0.10.0.md", "docs/indexing-service.md", ".github/dependabot.yml"), set())

    def test_a_node_only_change_runs_no_python(self) -> None:
        checks = runs("backend/nodejs/apps/src/libs/errors/backend-error.ts")
        self.assertTrue({"node_unit", "node_build", "codeql_javascript", "e2e_smoke"} <= checks)
        self.assertFalse(checks & (PYTHON_CHECKS | MATRIX | {"frontend"}))

    def test_the_generated_node_file_type_table_runs_the_python_parity_test(self) -> None:
        checks = runs("backend/nodejs/apps/src/modules/storage/mimetypes/file-types.generated.ts")
        self.assertTrue({"node_unit", "python_unit"} <= checks)

    def test_the_minted_token_shapes_run_both_principal_kind_tests(self) -> None:
        checks = runs("backend/nodejs/apps/tests/modules/oauth_provider/fixtures/minted-token-shapes.json")
        self.assertTrue({"node_unit", "python_unit"} <= checks)

    def test_the_node_files_the_python_filter_parity_tests_read_run_them(self) -> None:
        # test_people_filter_contract.py, test_person_roles_contract.py and test_filter_schema.py pin these to Python.
        for path in (
            "backend/nodejs/apps/src/libs/validators/person-roles.ts",
            "backend/nodejs/apps/src/libs/validators/request-filters.ts",
            "backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml",
            "backend/nodejs/apps/src/modules/mcp/entity.tools.ts",
            "backend/nodejs/apps/src/modules/enterprise_search/validators/es_validators.ts",
            "backend/nodejs/apps/tests/contract/people-filter-cases.json",
        ):
            with self.subTest(path=path):
                self.assertTrue({"node_unit", "python_unit"} <= runs(path))

    def test_the_node_files_that_name_the_dashboard_tools_run_the_python_test_that_compares_them(self) -> None:
        # tests/unit/harness/test_dashboards_tools.py reads the names Node keeps a suggested dashboard private by.
        triggers = _workflow("unit-test.yml")[True]["pull_request"]["paths"]
        self.assertIn("backend/nodejs/apps/src/**", triggers)
        for name in ("domain/dashboard-proposals.ts", "domain/node-capabilities.ts", "projection/frames.ts"):
            with self.subTest(name=name):
                path = f"backend/nodejs/apps/src/modules/agent-harness/{name}"
                self.assertTrue((ROOT / path).is_file())
                self.assertTrue({"node_unit", "python_unit"} <= runs(path))

    def test_the_local_mount_path_tables_run_both_the_node_and_the_python_reader(self) -> None:
        # local-mount-path.test.ts (Node) and test_storage_search_mount_root.py (Python) read the same two tables.
        for name in ("local-mount-path.cases.json", "local-mount-path.generated.json"):
            with self.subTest(name=name):
                checks = runs(f"backend/nodejs/apps/tests/modules/storage/providers/{name}")
                self.assertTrue({"node_unit", "python_unit"} <= checks)

    def test_the_dashboard_contract_runs_both_readers(self) -> None:
        # test_contract_vectors.py (Python) and contract-vectors.test.ts (Node) read the same files.
        triggers = _workflow("unit-test.yml")[True]["pull_request"]["paths"]
        self.assertIn("contracts/dashboards/**", triggers)
        for name in ("definition.schema.json", "vectors/definitions.json"):
            with self.subTest(name=name):
                checks = runs(f"contracts/dashboards/{name}")
                self.assertTrue({"node_unit", "python_unit"} <= checks)
                self.assertFalse(checks & {"frontend", "node_build"})

    def test_a_migration_revision_runs_the_node_epoch_tests(self) -> None:
        checks = runs("backend/db/versions/conversation/0012_temporary_chat.py")
        self.assertIn("node_unit", checks)
        self.assertFalse(checks & {"frontend", "node_build"})

    def test_the_surface_snapshot_runs_the_node_tests_that_read_it(self) -> None:
        checks = runs("backend/db/surface.snapshot.txt")
        self.assertIn("node_unit", checks)
        self.assertFalse(checks & {"frontend", "node_build"})

    def test_the_key_value_access_map_test_runs_the_python_unit_job_that_runs_it(self) -> None:
        checks = runs("backend/db/tests/test_kv_access_map.py")
        self.assertIn("python_unit", checks)
        self.assertFalse(checks & {"frontend", "node_build"})

    def test_a_deployment_shell_script_runs_the_pipe_reader_guard(self) -> None:
        # tests/unit/deployment/test_pipe_readers_under_pipefail.py reads every deployment script.
        for path in ("deployment/helm/aws/deploy.sh", "deployment/docker-compose/install.sh", "deployment/native/lib.sh"):
            with self.subTest(path=path):
                self.assertIn("python_unit", runs(path))

    def test_a_python_only_change_runs_no_node_or_frontend(self) -> None:
        checks = runs("backend/python/app/connectors/sources/jira/connector.py")
        self.assertTrue(PYTHON_CHECKS <= checks)
        self.assertFalse(checks & {"node_unit", "node_build", "frontend", "codeql_javascript"})

    def test_any_python_change_runs_every_matrix_leg(self) -> None:
        # The suites' shared conftest loads most of app/, so none can be narrowed.
        for path in (
            "backend/python/app/services/messaging/kafka/handlers/record.py",
            "backend/python/app/services/vector_db/qdrant/qdrant.py",
            "backend/python/app/modules/transformers/blob_storage.py",
            "backend/python/tests/integration/graph_db/test_new_e2e.py",
            "backend/python/pyproject.toml",
        ):
            with self.subTest(path=path):
                self.assertEqual(runs(path) & MATRIX, MATRIX)
                if path.startswith("backend/python/app/"):
                    self.assertIn("redis_cluster", runs(path))

    def test_a_compose_file_the_graph_legs_start_runs_them(self) -> None:
        for name in ("messaging", "vector-db", "graph-db"):
            with self.subTest(name=name):
                self.assertIn("matrix_graph", runs(f"deployment/docker-compose/integration/docker-compose.integration.{name}.yml"))

    def test_a_test_stack_whose_ports_are_checked_runs_the_unit_tests(self) -> None:
        stacks = [f"deployment/docker-compose/integration/docker-compose.integration.{name}.yml"
                  for name in ("arango", "neo4j", "graph-db", "kv", "messaging", "redis-cluster", "vector-db")]
        for path in (*stacks, "integration-tests/harness/fault/docker-compose.yml"):
            with self.subTest(path=path):
                self.assertIn("python_unit", runs(path))

    def test_node_storage_runs_the_storage_legs_only(self) -> None:
        self.assertEqual(runs("backend/nodejs/apps/src/modules/storage/storage.service.ts") & MATRIX, {"matrix_storage"})

    def test_the_node_key_value_service_runs_the_storage_and_kv_legs(self) -> None:
        # the kv suite reads and writes through the Node service too (tests/integration/kv/test_kv_cross_language.py)
        for path in ("backend/nodejs/apps/src/libs/services/keyValueStore.service.ts",
                     "backend/nodejs/apps/src/libs/keyValueStore/providers/RedisDistributedKeyValueStore.ts"):
            with self.subTest(path=path):
                self.assertEqual(runs(path) & MATRIX, {"matrix_storage", "matrix_kv"})

    def test_the_node_manifest_runs_the_kv_leg(self) -> None:
        # the kv suite installs the Node packages and runs the Node driver, so a manifest-only change runs it as the lock does
        for path in ("backend/nodejs/apps/package.json", "backend/nodejs/apps/package-lock.json"):
            with self.subTest(path=path):
                self.assertEqual(runs(path) & MATRIX, {"matrix_storage", "matrix_kv"})

    def test_node_code_outside_storage_runs_no_matrix_leg(self) -> None:
        self.assertEqual(runs("backend/nodejs/apps/src/modules/enterprise_search/controller/es_controller.ts") & MATRIX, set())

    def test_the_redis_cluster_job_runs_on_any_backend_change(self) -> None:
        # Its Node step runs the whole suite in cluster mode, and its Python suite
        # imports the messaging scenarios.
        for path in (
            "backend/nodejs/apps/tests/libs/services/redis/clusterRedisProvider.integration.test.ts",
            "backend/nodejs/apps/src/libs/errors/backend-error.ts",
            "backend/nodejs/apps/.mocharc.yaml",
            "backend/nodejs/apps/tsconfig.test.json",
            "backend/python/tests/integration/messaging/report_scenario.py",
            "backend/python/tests/support/require_service.py",
        ):
            with self.subTest(path=path):
                self.assertIn("redis_cluster", runs(path))
        self.assertNotIn("redis_cluster", runs("frontend/app/(main)/chat/page.tsx"))

    def test_a_helper_the_integration_suites_import_runs_every_python_leg(self) -> None:
        for path in (
            "backend/python/tests/support/vector_db.py",
            "backend/python/tests/unit/modules/pipeline/fakes.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(runs(path) & PYTHON_LEGS, PYTHON_LEGS)
        self.assertEqual(runs("backend/python/tests/unit/modules/pipeline/test_other.py") & MATRIX, set())

    def test_a_frontend_change_runs_the_frontend_checks_only(self) -> None:
        checks = runs("frontend/app/(main)/chat/page.tsx")
        self.assertEqual(checks, {"frontend", "codeql_javascript", "e2e_smoke"})

    def test_the_sort_fields_the_api_checks_run_the_python_unit_tests(self) -> None:
        # test_knowledge_hub_sort_matches_spec.py reads this file; a pull request
        # that changes only it must not skip the check that rejects a bad value.
        checks = runs("frontend/app/(main)/knowledge-base/sort-fields.json")
        self.assertTrue({"frontend", "python_unit"} <= checks)

    def test_the_reason_markers_the_writer_inventory_reads_run_the_python_unit_tests(self) -> None:
        for path in ("frontend/lib/utils/wait-reason.ts", "frontend/lib/utils/rate-limit-pause.ts"):
            self.assertTrue({"frontend", "python_unit"} <= runs(path), path)

    def test_a_workflow_change_runs_its_own_checks_and_the_actions_scan(self) -> None:
        checks = runs(".github/workflows/unit-test.yml")
        self.assertTrue({"node_unit", "python_unit", "redis_cluster", "codeql_actions"} <= checks)

    def test_a_change_to_these_rules_runs_everything(self) -> None:
        self.assertEqual(runs("README.md", "scripts/pr_changes.py"), set(pc.NAMES))
        self.assertEqual(runs(".github/actions/pr-changes/action.yml"), set(pc.NAMES))

    def test_no_list_or_a_cut_off_list_runs_everything(self) -> None:
        self.assertEqual(runs(), set(pc.NAMES))
        self.assertEqual(set(pc.decide(["README.md"] * pc.FILES_API_LIMIT)), set(pc.NAMES))

    def test_codeql_analyses_only_the_changed_languages(self) -> None:
        include = json.loads(pc.codeql_matrix(pc.decide(["backend/python/app/x.py"])))
        self.assertEqual(include, [{"language": "python", "build-mode": "none"}])
        self.assertEqual(json.loads(pc.codeql_matrix(pc.decide(["README.md"]))), [])
        every = json.loads(pc.codeql_matrix(pc.everything()))
        self.assertEqual([entry["language"] for entry in every], ["actions", "javascript-typescript", "python"])


class TestNothingTheOldTriggersCoveredIsDropped(unittest.TestCase):
    """Each workflow's own trigger paths still start at least one of its jobs."""

    def _paths(self, workflow: str) -> list[str]:
        on = _workflow(workflow).get(True) or _workflow(workflow)["on"]
        return on["pull_request"]["paths"]

    def test_unit_test_triggers(self) -> None:
        for glob in self._paths("unit-test.yml"):
            with self.subTest(glob=glob):
                self.assertTrue(
                    runs(_example(glob)) & {"node_unit", "python_unit", "redis_cluster", "sandbox_live"}
                )

    def test_a_change_to_a_shipped_mcp_scopes_list_runs_the_node_unit_tests_that_compare_them(self) -> None:
        for path in (
            "backend/env.template",
            "deployment/docker-compose/env.template",
            "deployment/docker-compose/hot-reload/docker-compose.dev.arango.yml",
            "deployment/docker-compose/beta/docker-compose.build.neo4j.slim.yml",
            "deployment/docker-compose/docker-compose.integration.neo4j.yml",
        ):
            with self.subTest(path=path):
                self.assertIn("node_unit", runs(path))

    def test_what_the_janitor_switch_test_reads_runs_the_python_unit_tests_alone(self) -> None:
        for path in (
            "docs/agent-harness-v2/guides/operator-guide.md",
            "deployment/docker-compose/ADVANCED_DEPLOYMENT.md",
            "deployment/docker-compose/env.template",
            "deployment/docker-compose/docker-compose.prod-legacy.yml",
            "deployment/docker-compose/beta/docker-compose.build.neo4j.slim.yml",
            "deployment/docker-compose/hot-reload/docker-compose.dev.neo4j.yml",
            "deployment/helm/pipeshub-ai/README.md",
            "deployment/helm/pipeshub-ai/values.yaml",
            "deployment/helm/pipeshub-ai/templates/_helpers.tpl",
        ):
            with self.subTest(path=path):
                self.assertIn("python_unit", runs(path))
                self.assertTrue(pc.matches(path, self._paths("unit-test.yml")))

    def test_storage_backends_triggers_on_what_its_mongo_conversation_contract_imports(self) -> None:
        itest = ROOT / "backend/nodejs/apps/tests/stores/mongo-conversation.itest.ts"
        imported = re.findall(r"from '\.\./\.\./(src/[^']+)'", itest.read_text())
        self.assertTrue(imported)
        globs = self._paths("storage-backends.yml")
        for module in imported:
            path = f"backend/nodejs/apps/{module}.ts"
            with self.subTest(path=path):
                self.assertTrue(pc.matches(path, globs))

    def test_sandbox_live_runs_on_sandbox_changes_only(self) -> None:
        for path in (
            "deployment/sandbox/Dockerfile",
            "backend/python/app/sandbox/docker_proxy.py",
            "backend/python/app/agent_loop_lib/sandbox/coding/docker.py",
        ):
            with self.subTest(path=path):
                self.assertIn("sandbox_live", runs(path))
        self.assertNotIn("sandbox_live", runs("backend/python/app/connectors/core/base.py"))

    def test_backend_matrix_triggers(self) -> None:
        # Every old trigger still starts the storage job; every one outside Node
        # still starts every Python leg, which run no Node.
        for glob in self._paths("backend-matrix.yml"):
            with self.subTest(glob=glob):
                checks = runs(_example(glob))
                self.assertIn("matrix_storage", checks)
                if not glob.startswith("backend/nodejs/"):
                    self.assertEqual(checks & PYTHON_LEGS, PYTHON_LEGS)

    def test_every_backend_matrix_suite_has_a_check(self) -> None:
        include = _workflow("backend-matrix.yml")["jobs"]["backend"]["strategy"]["matrix"]["include"]
        for suite in {entry["suite"] for entry in include} | {"storage"}:
            self.assertIn(f"matrix_{suite}", pc.NAMES)

    def test_the_codeql_languages_match_the_checks(self) -> None:
        self.assertEqual(set(pc.CODEQL_LANGUAGES), {name for name in pc.NAMES if name.startswith("codeql_")})


_TESTS_IMPORT = re.compile(r"^\s*(?:from|import)\s+(tests(?:\.\w+)+)", re.M)


def _module_file(python: Path, module: str) -> Path | None:
    """The file ``module`` names, or for ``from tests.a import b`` the one ``tests.a`` names."""
    while module.count(".") >= 1:
        path = python.joinpath(*module.split("."))
        for candidate in (path.with_suffix(".py"), path / "__init__.py"):
            if candidate.exists():
                return candidate
        module = module.rsplit(".", 1)[0]
    return None


def _tests_imports(path: Path, python: Path) -> set[str]:
    """Every ``tests...`` module a file may import: relative imports resolved, and ``from tests.a import b`` also as ``tests.a.b``."""
    package = ".".join(path.relative_to(python).parent.parts)
    # The pattern also reads a file that does not parse.
    found = set(_TESTS_IMPORT.findall(path.read_text(encoding="utf-8", errors="ignore")))
    return found | {module for module in _imports(path, package) if module.split(".")[0] == "tests"}


def _helpers_the_integration_tests_import() -> set[str]:
    python = ROOT / "backend" / "python"
    integration = python / "tests" / "integration"
    todo = list(integration.rglob("*.py"))
    seen: set[Path] = set()
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        for module in _tests_imports(path, python):
            found = _module_file(python, module)
            if found is not None and found not in seen:
                todo.append(found)
    return {
        path.relative_to(ROOT).as_posix()
        for path in seen
        if integration not in path.parents and path.name != "__init__.py"
    }


class TestEveryImportedHelperIsCovered(unittest.TestCase):
    """A helper the integration suites import must start them when it changes."""

    def test_the_matrix_rules_and_trigger_list_every_helper(self) -> None:
        helpers = _helpers_the_integration_tests_import()
        self.assertTrue(helpers, "the import walk found nothing, so it checked nothing")
        on = _workflow("backend-matrix.yml").get(True) or _workflow("backend-matrix.yml")["on"]
        trigger = on["pull_request"]["paths"]
        for path in sorted(helpers):
            with self.subTest(path=path):
                self.assertTrue(pc.matches(path, pc.MATRIX_PYTHON))
                self.assertTrue(pc.matches(path, trigger))


_APP_IMPORT = re.compile(r"^\s*(?:from|import)\s+(app(?:\.\w+)+)", re.M)


def _app_files_the_record_diagnostics_integration_tests_import() -> set[str]:
    python = ROOT / "backend" / "python"
    tests = [
        *python.joinpath("tests/integration/graph_db").rglob("*record_diagnostics*.py"),
        python / "tests" / "unit" / "attempt_start.py",
    ]
    found: set[str] = set()
    for path in tests:
        for module in _APP_IMPORT.findall(path.read_text(encoding="utf-8", errors="ignore")):
            file = _module_file(python, module)
            if file is not None and file.name != "__init__.py":
                found.add(file.relative_to(ROOT).as_posix())
    return found


class TestTheRecordDiagnosticsGraphTestsRunWhenTheirCodeChanges(unittest.TestCase):
    """The real-graph record diagnostics tests drive these modules (the event processor among them), so a change to one starts the graph job."""

    def test_every_app_module_they_import_is_a_trigger(self) -> None:
        modules = _app_files_the_record_diagnostics_integration_tests_import()
        self.assertIn("backend/python/app/events/events.py", modules, "the import walk missed the event processor")
        on = _workflow("backend-matrix.yml").get(True) or _workflow("backend-matrix.yml")["on"]
        trigger = on["pull_request"]["paths"]
        for path in sorted(modules):
            with self.subTest(path=path):
                self.assertTrue(pc.matches(path, pc.MATRIX_PYTHON))
                self.assertTrue(pc.matches(path, trigger))


class TestTheActionAndWorkflowsAgree(unittest.TestCase):
    def test_the_action_exposes_every_output(self) -> None:
        action = yaml.safe_load((ROOT / ".github/actions/pr-changes/action.yml").read_text())
        self.assertEqual(set(action["outputs"]), set(pc.NAMES) | {"codeql_languages", "integration_shards"})

    def test_workflows_read_only_outputs_that_exist(self) -> None:
        known = set(pc.NAMES) | {"codeql_languages", "integration_shards"}
        for path in WORKFLOWS.glob("*.yml"):
            used = set(re.findall(r"needs\.changes\.outputs\.(\w+)", path.read_text()))
            job = (yaml.safe_load(path.read_text()).get("jobs") or {}).get("changes") or {}
            used |= {re.sub(r"\W", "", v.split(".")[-1]) for v in (job.get("outputs") or {}).values()}
            with self.subTest(workflow=path.name):
                self.assertLessEqual(used, known)

    def test_the_outputs_are_written_for_github(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            listed = Path(tmp, "files.txt")
            listed.write_text("frontend/app/page.tsx\n")
            output = Path(tmp, "out")
            summary = Path(tmp, "summary")
            env = {"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)}
            with unittest.mock.patch.dict("os.environ", env), unittest.mock.patch("sys.stdout"):
                self.assertEqual(pc.main(["--files", str(listed)]), 0)
            written = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(written["frontend"], "true")
        self.assertEqual(written["python_unit"], "false")
        self.assertEqual(json.loads(written["codeql_languages"]), [{"language": "javascript-typescript", "build-mode": "none"}])
        self.assertEqual(json.loads(written["integration_shards"]), ["core"])


ALL_SHARDS = set(pc.IT_SHARDS)
CONNECTOR_SHARD_NAMES = set(pc.CONNECTOR_SHARDS)
IT = ROOT / "integration-tests"
APP = ROOT / "backend" / "python" / "app"


def shards(*paths: str) -> set[str]:
    return set(pc.integration_shards(list(paths)))


class TestIntegrationShards(unittest.TestCase):
    def test_docs_unit_tests_and_other_workflows_run_no_shard(self) -> None:
        for path in (
            "README.md",
            "backend/python/tests/unit/connectors/test_x.py",
            "backend/nodejs/apps/tests/modules/auth/auth.test.ts",
            "frontend/lib/format.test.ts",
            "integration-tests/unit/test_indexing_wait.py",
            ".github/workflows/unit-test.yml",
            "scripts/test_pr_changes.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(shards(path), set())

    def test_the_helper_unit_tests_still_run_when_no_shard_does(self) -> None:
        self.assertIn("integration_helpers", runs("integration-tests/unit/test_indexing_wait.py"))
        self.assertNotIn("integration_helpers", runs("backend/python/tests/unit/x.py"))

    def test_a_connectors_own_code_runs_its_shard_and_core(self) -> None:
        self.assertEqual(shards("backend/python/app/connectors/sources/gitlab/connector.py"), {"connectors-4", "core"})
        # The demo connector reads Zendesk's status tables, so its suite runs too.
        self.assertEqual(shards("backend/python/app/connectors/sources/zendesk/connector.py"), {"connectors-6", "core", "demo"})
        self.assertEqual(shards("backend/python/app/sources/client/s3/s3.py"), {"connectors-1", "connectors-5", "core"})
        self.assertEqual(shards("backend/python/app/sources/external/google/drive.py"), {"connectors-2", "connectors-5", "core"})
        # Their live suites run on dispatch only, so a change must run the simulator suite. connectors-4 is gitlab_sim:
        # GitLab's code sync is built on GitHub's.
        for name in ("github", "github_teams"):
            self.assertEqual(shards(f"backend/python/app/connectors/sources/{name}/connector.py"), {"connectors-4", "connectors-5", "core"})
        self.assertEqual(shards("backend/python/app/connectors/sources/linear/connector.py"), {"connectors-6", "core", "demo"})

    def test_a_connector_with_no_suite_runs_core(self) -> None:
        self.assertEqual(shards("backend/python/app/connectors/sources/asana/connector.py"), {"core"})

    def test_shared_or_unlisted_connector_code_runs_every_shard(self) -> None:
        for path in (
            "backend/python/app/sources/client/http/http_client.py",
            "backend/python/app/sources/client/iclient.py",
            "backend/python/app/connectors/sources/atlassian/core/html_utils.py",
            "backend/python/app/connectors/sources/microsoft/common.py",
            "backend/python/app/connectors/sources/a_new_one/connector.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(shards(path), ALL_SHARDS)

    def test_the_page_ocr_journeys_and_their_fake_model_run_only_the_page_ocr_shard(self) -> None:
        for path in (
            "integration-tests/parsers/test_parsing_service_page_ocr.py",
            "integration-tests/parsers/fixtures/outlined_40.pdf",
            "integration-tests/perf/fake_ai/server.py",
            "deployment/docker-compose/integration/docker-compose.integration.fake-ai.yml",
        ):
            with self.subTest(path=path):
                self.assertEqual(shards(path), {"parsing_page_ocr"})
        # The rest of perf/ has a workflow of its own and starts no stack.
        self.assertEqual(shards("integration-tests/perf/bench_costclass.py"), set())

    def test_the_container_variant_of_the_page_ocr_shard_runs_only_nightly_and_on_dispatch(self) -> None:
        """Parsing in its own container is the same journeys on a second stack: no path selects it (the page OCR shard
        does), and the workflow adds the parsing overlay for it alone."""
        for path in (
            "integration-tests/parsers/test_parsing_service_page_ocr.py",
            "backend/python/app/modules/parsers/pdf/page_ocr.py",
            "deployment/docker-compose/integration/docker-compose.integration.parsing.yml",
        ):
            with self.subTest(path=path):
                self.assertNotIn("parsing_page_ocr_container", shards(path))
        text = (ROOT / ".github" / "workflows" / "integration-tests.yml").read_text()
        self.assertIn("PARSING_COMPOSE=-f $IT_COMPOSE/docker-compose.integration.parsing.yml", text)
        self.assertEqual(text.count('parsing_page_ocr_container) MARKERS="parsing_page_ocr" ;;'), 2)
        self.assertIn('"core","demo","parsing_page_ocr","parsing_page_ocr_container","ai_agents"]', text)
        self.assertNotIn('"core","demo","parsing_page_ocr","parsing_page_ocr_container"]', text, "not an it-all shard")

    def test_the_page_ocr_dispatch_choices_run_the_suite_on_the_right_stack(self) -> None:
        """A one-marker dispatch of either page OCR choice selects the suite's own marker, with the fake model and, for
        the container choice, the parsing overlay; and the cost workflow uses the overlay the integration stack can start."""
        text = (ROOT / ".github" / "workflows" / "integration-tests.yml").read_text()
        self.assertEqual(
            text.count('dispatch)     MARKERS="${CONNECTORS_INPUT/parsing_page_ocr_container/parsing_page_ocr}" ;;'), 2
        )
        wf = yaml.safe_load(text)
        step = next(s for s in wf["jobs"]["integration-tests"]["steps"] if s.get("name") == "Use the fake model provider")
        self.assertIn("matrix.shard == 'dispatch'", step["if"])
        self.assertIn("startsWith(github.event.inputs.connectors, 'parsing_page_ocr')", step["if"])
        self.assertIn('variant="$CONNECTORS_INPUT"', step["run"])
        self.assertIn('[ "$variant" = parsing_page_ocr_container ]', step["run"])
        cost = (ROOT / ".github" / "workflows" / "parsing-page-ocr-cost.yml").read_text()
        self.assertIn("-f integration/docker-compose.integration.parsing.yml", cost)
        self.assertNotIn("-f docker-compose.parsing.yml", cost)

    def test_the_page_ocr_runs_configure_the_fake_model_before_the_provider_check_and_skip_the_browser_tests(self) -> None:
        """The provider check validates what the fake-model step exports, so it comes after it; and the browser tests,
        which need a model that answers from documents, do not run for the page OCR dispatches."""
        text = (ROOT / ".github" / "workflows" / "integration-tests.yml").read_text()
        job = yaml.safe_load(text)["jobs"]["integration-tests"]
        names = [s.get("name") for s in job["steps"]]
        self.assertLess(names.index("Use the fake model provider"), names.index("Check the AI model provider"))
        self.assertLess(names.index("Select the Compose layout"), names.index("Use the fake model provider"))
        playwright = job["env"]["RUN_PLAYWRIGHT"]
        self.assertIn("!startsWith(github.event.inputs.connectors, 'parsing_page_ocr')", playwright)

    def test_the_cost_job_seeds_the_model_as_the_admin_session(self) -> None:
        """The model settings routes refuse an OAuth app token, so the seed helpers must sign in as the admin user."""
        wf = yaml.safe_load((ROOT / ".github" / "workflows" / "parsing-page-ocr-cost.yml").read_text())
        env = wf["jobs"]["cost"]["env"]
        self.assertEqual(env["PIPESHUB_TEST_ENV"], "local")
        self.assertIn("PIPESHUB_TEST_USER_EMAIL", env)
        self.assertIn("PIPESHUB_TEST_USER_PASSWORD", env)

    def test_the_cost_workflow_runs_on_its_overlay_fails_on_a_failed_run_and_waits_for_the_services(self) -> None:
        text = (ROOT / ".github" / "workflows" / "parsing-page-ocr-cost.yml").read_text()
        paths = yaml.safe_load(text)[True]["pull_request"]["paths"]
        self.assertIn("deployment/docker-compose/integration/docker-compose.integration.parsing.yml", paths)
        self.assertIn("set -euo pipefail", text)
        # The image keeps the application under /app/python; the driver imports it from there.
        self.assertIn("exec -T -w /app/python -e PYTHONPATH=/app/python", text)
        self.assertLess(text.index("/api/v1/health/services"), text.index("seed_fake_ai.py"))

    def test_a_connectors_tests_run_its_shard(self) -> None:
        self.assertEqual(shards("integration-tests/connectors/zendesk/test_zendesk_full.py"), {"connectors-6", "core"})
        self.assertEqual(shards("integration-tests/connectors/sharepoint/test_x.py"), {"connectors-3", "core"})
        self.assertEqual(shards("integration-tests/connectors/github_teams/test_x.py"), {"connectors-5", "core"})
        self.assertEqual(shards("integration-tests/connectors/linear/test_x.py"), {"connectors-6", "core"})
        self.assertEqual(shards("integration-tests/connectors/demo/test_demo.py"), {"demo"})
        self.assertEqual(shards("integration-tests/connectors/cifs/test_x.py"), {"core"})
        # Their live suites run on dispatch only.
        self.assertEqual(shards("integration-tests/connectors/google_drive_individual/test_x.py"), {"core"})
        self.assertEqual(shards("integration-tests/connectors/github_personal/test_x.py"), {"core"})
        self.assertEqual(shards("integration-tests/connectors/local_fs/local_fs_sim_world.py"), {"connectors-1"})

    def test_the_desktop_local_fs_code_runs_the_local_fs_sim_shard(self) -> None:
        for path in (
            "frontend/electron/local-sync/manager.ts",
            "frontend/electron/tsconfig.json",
            "frontend/package.json",
            "frontend/package-lock.json",
        ):
            with self.subTest(path=path):
                self.assertEqual(shards(path), {"connectors-1", "core"})
        self.assertEqual(shards("frontend/electron/main.ts"), {"core"})
        self.assertEqual(shards("integration-tests/connectors/scenario_matrix.py"), ALL_SHARDS)

    def test_a_connector_test_helper_other_suites_import_runs_their_shards_too(self) -> None:
        # MinIO subclasses S3's storage helper, and the cleanup tests on core use MinIO's.
        self.assertEqual(shards("integration-tests/connectors/s3/s3_storage_helper.py"), {"connectors-1", "connectors-5", "core"})
        # core: jira_sim and the live GitHub and GitLab suites run on dispatch only, which the rules count as core.
        self.assertEqual(shards("integration-tests/connectors/jira/jira_block_utils.py"), {"connectors-2", "core"})

    def test_markdown_the_code_or_tests_read_is_not_docs(self) -> None:
        self.assertEqual(shards("integration-tests/parsers/fixtures/research.md"), {"core"})
        self.assertEqual(shards("integration-tests/connectors/zendesk/README.md"), {"connectors-6", "core"})
        self.assertEqual(shards("backend/python/app/agents/skills/x/SKILL.md"), ALL_SHARDS)
        self.assertEqual(shards("docs/indexing-service.md", "changelog/1.0.0.md"), set())
        self.assertEqual(shards("integration-tests/README.md"), set())

    def test_the_response_validation_helper_runs_the_connector_suites_that_validate_with_it(self) -> None:
        # validation/graph_entity_validator.py puts it on sys.path and imports response_validator.
        self.assertTrue({"connectors-2", "connectors-3", "connectors-4"} <= shards("integration-tests/response-validation/helper/response_validator.py"))
        self.assertEqual(shards("integration-tests/response-validation/auth/integration_test_userAccount.py"), {"core"})

    def test_core_only_tests_and_the_frontend_run_core(self) -> None:
        for path in (
            "integration-tests/security/test_connection_limits.py",
            "integration-tests/resilience/test_restart.py",
            "frontend/app/(main)/chat/page.tsx",
            "frontend/tests/e2e/workspace/oauth-apps.spec.ts",
        ):
            with self.subTest(path=path):
                self.assertEqual(shards(path), {"core"})

    def test_the_demo_model_list_runs_demo(self) -> None:
        self.assertEqual(shards("backend/python/tests/evals/chat_models.py"), {"demo"})

    def test_shared_code_and_the_suites_own_setup_run_every_shard(self) -> None:
        for path in (
            "backend/nodejs/apps/src/modules/auth/routes/userAccount.routes.ts",
            "backend/python/app/modules/indexing/run.py",
            "integration-tests/helper/pipeshub_users.py",
            "integration-tests/conftest.py",
            "integration-tests/retrieval/test_x.py",
            "integration-tests/uv.lock",
            "deployment/docker-compose/integration/docker-compose.integration.neo4j.yml",
            ".github/workflows/integration-tests.yml",
            "scripts/shard_balance.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(shards(path), ALL_SHARDS)

    def test_a_change_to_these_rules_or_no_list_runs_every_shard(self) -> None:
        self.assertEqual(shards("README.md", "scripts/pr_changes.py"), ALL_SHARDS)
        self.assertEqual(shards(), ALL_SHARDS)
        self.assertEqual(set(pc.integration_shards(["README.md"] * pc.FILES_API_LIMIT)), ALL_SHARDS)

    def test_shards_come_out_in_the_workflows_order(self) -> None:
        listed = list(pc.integration_shards(["frontend/app/page.tsx", "integration-tests/connectors/zendesk/test_x.py"]))
        self.assertEqual(listed, ["connectors-6", "core"])


def _imports(path: Path, package: str) -> set[str]:
    """Absolute module names a file imports, with relative imports resolved."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
    except SyntaxError:
        return set()
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")[: len(package.split(".")) - node.level + 1]
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            found.add(module)
            found |= {f"{module}.{alias.name}" for alias in node.names}
    return found


def _connector_folder(module_path: str) -> str | None:
    """The connector folder name a slash path under one of the roots is in."""
    for root in pc.CONNECTOR_ROOTS:
        prefix = root.removeprefix("backend/python/") + "/"
        if module_path.startswith(prefix):
            rest = module_path[len(prefix):].split("/")
            return rest[0] if len(rest) > 1 else None
    return None


def _not_folders(roots: Path, repo: Path) -> list[str]:
    """The paths a roots file lists that are not folders under ``repo``; none when there is no file."""
    if not roots.is_file():
        return []
    listed = pc.extra_connector_paths(str(roots))
    return [p for kind in ("root", "core") for p in listed[kind] if not (repo / p).is_dir()]


class TestExtraConnectorRoots(unittest.TestCase):
    """scripts/extra-connector-roots.txt, when a build has one, adds connector roots and framework folders."""

    @staticmethod
    def _load(roots: str | None, make_folders: bool = True):
        """pr_changes.py loaded from a scratch repository's scripts/, with ``roots`` as its roots file. The folders it
        lists are created there unless ``make_folders`` is False."""
        import importlib.util
        import shutil

        with tempfile.TemporaryDirectory() as name:
            repo = Path(name)
            scripts = repo / "scripts"
            scripts.mkdir()
            shutil.copy(Path(pc.__file__), scripts / "pr_changes.py")
            if roots is not None:
                (scripts / "extra-connector-roots.txt").write_text(roots)
                for line in roots.splitlines():
                    words = line.split("#", 1)[0].split()
                    if make_folders and len(words) == 2 and not words[1].startswith("/") and ".." not in words[1].split("/"):
                        (repo / words[1]).mkdir(parents=True, exist_ok=True)
            spec = importlib.util.spec_from_file_location(f"pr_changes_{id(repo)}", scripts / "pr_changes.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

    def test_without_the_file_nothing_changes(self) -> None:
        plain = self._load(None)
        self.assertEqual(plain.CONNECTOR_ROOTS, pc.CONNECTOR_ROOTS[:3])
        self.assertEqual(plain.CONNECTOR_CORE, ("backend/python/app/connectors/core", "backend/python/app/ee/permission_sync"))
        extra = "backend/python/app/more/sources/s3/x.py"
        self.assertEqual(plain._integration_shards_for(extra), plain._integration_shards_for("backend/python/app/x.py"))

    def test_a_folder_under_an_extra_root_follows_its_connectors_rule(self) -> None:
        more = self._load("# downstream\nroot backend/python/app/more/sources/\n\ncore backend/python/app/more/core  # framework\n")
        self.assertEqual(more.CONNECTOR_ROOTS[3:], ("backend/python/app/more/sources",))
        self.assertEqual(more.CONNECTOR_CORE[2:], ("backend/python/app/more/core",))
        for name in ("s3", "jira"):
            with self.subTest(name=name):
                self.assertEqual(
                    more._integration_shards_for(f"backend/python/app/more/sources/{name}/x.py"),
                    more._integration_shards_for(f"backend/python/app/connectors/sources/{name}/x.py"),
                )

    def test_markdown_under_an_extra_root_follows_its_folders_rule(self) -> None:
        more = self._load("root tools/connectors\ncore tools/framework\n")
        for extra, built_in in (
            ("tools/connectors/zendesk/README.md", "backend/python/app/connectors/sources/zendesk/README.md"),
            ("tools/connectors/README.md", "backend/python/app/connectors/sources/README.md"),
            ("tools/framework/README.md", "backend/python/app/connectors/core/README.md"),
        ):
            with self.subTest(path=extra):
                self.assertEqual(more._integration_shards_for(extra), more._integration_shards_for(built_in))
                self.assertTrue(more._integration_shards_for(extra))

    def test_a_core_and_a_root_that_nest_stop_the_script(self) -> None:
        for nested in (
            "root tools/connectors\ncore tools/connectors/core\n",
            "core tools/framework\nroot tools/framework/sources\n",
            "core backend/python/app/connectors/sources/core\n",
        ):
            with self.subTest(file=nested), self.assertRaises(SystemExit) as stopped:
                self._load(nested)
            self.assertIn("overlap", str(stopped.exception))

    def test_a_downstream_listing_of_ee_takes_the_place_of_the_built_in_permission_readers(self) -> None:
        for listed, kind in (("core backend/python/app/ee\n", "core"), ("root backend/python/app/ee\n", "root")):
            with self.subTest(file=listed):
                more = self._load(listed)
                self.assertNotIn("backend/python/app/ee/permission_sync", more.CONNECTOR_CORE)
                folders = more.CONNECTOR_CORE if kind == "core" else more.CONNECTOR_ROOTS
                self.assertIn("backend/python/app/ee", folders)

    def test_listed_paths_are_normalised(self) -> None:
        more = self._load("root ./tools/connectors/\ncore tools//framework\n")
        self.assertEqual(more.CONNECTOR_ROOTS[3:], ("tools/connectors",))
        self.assertEqual(more.CONNECTOR_CORE[2:], ("tools/framework",))

    def test_a_path_that_leaves_the_repository_or_names_no_folder_stops_the_script(self) -> None:
        for bad in ("root /tools/connectors\n", "root ../connectors\n", "core tools/../framework\n", "root ./\n", "core .\n"):
            with self.subTest(line=bad), self.assertRaises(SystemExit):
                self._load(bad)

    def test_nested_connector_roots_stop_the_script(self) -> None:
        for nested in (
            "root tools/connectors\nroot tools/connectors/more\n",
            "root backend/python/app/connectors/sources/more\n",
            "root backend/python/app/sources\n",
            "root tools/connectors\nroot ./tools/connectors/\n",
        ):
            with self.subTest(file=nested), self.assertRaises(SystemExit) as stopped:
                self._load(nested)
            self.assertIn("overlap", str(stopped.exception))

    def test_a_checkout_of_only_scripts_loads_and_classifies(self) -> None:
        # The checks jobs check out scripts/ and .github/actions/ only: the listed folders are not on disk there.
        sparse = self._load("root tools/connectors\ncore tools/framework\n", make_folders=False)
        self.assertEqual(sparse.CONNECTOR_ROOTS[3:], ("tools/connectors",))
        self.assertEqual(
            sparse._integration_shards_for("tools/connectors/zendesk/x.py"),
            sparse._integration_shards_for("backend/python/app/connectors/sources/zendesk/x.py"),
        )

    def test_the_committed_roots_file_names_only_existing_folders(self) -> None:
        roots = ROOT / "scripts" / "extra-connector-roots.txt"
        self.assertEqual(_not_folders(roots, ROOT), [])
        with tempfile.TemporaryDirectory() as name:
            repo = Path(name)
            (repo / "scripts").mkdir()
            (repo / "tools" / "connectors").mkdir(parents=True)
            (repo / "tools" / "framework.py").write_text("")
            listed = repo / "scripts" / "extra-connector-roots.txt"
            listed.write_text("root tools/connectors\ncore tools/framework.py\nroot tools/gone\n")
            self.assertEqual(sorted(_not_folders(listed, repo)), ["tools/framework.py", "tools/gone"])

    def test_a_workflow_that_runs_the_action_on_some_paths_lists_what_runs_everything(self) -> None:
        # A path filter that missed one would skip the workflow on the very change that should run all of it.
        for workflow in sorted(WORKFLOWS.glob("*.yml")):
            text = workflow.read_text()
            triggers = text.split("\njobs:", 1)[0]
            if "uses: ./.github/actions/pr-changes" not in text or "\n    paths:\n" not in triggers:
                continue
            for glob in pc.EVERYTHING:
                with self.subTest(workflow=workflow.name, path=glob):
                    self.assertIn(f"      - '{glob}'\n", triggers)

    def test_a_change_to_the_file_runs_everything(self) -> None:
        self.assertEqual(runs("scripts/extra-connector-roots.txt"), set(pc.NAMES))
        self.assertEqual(shards("scripts/extra-connector-roots.txt"), ALL_SHARDS)

    def test_a_line_it_cannot_read_stops_the_script(self) -> None:
        for bad in ("backend/python/app/more/sources\n", "roots a\n", "root a b\n"):
            with self.subTest(line=bad), self.assertRaises(SystemExit):
                self._load(bad)


class TestTheShardRulesMatchTheRepository(unittest.TestCase):
    def test_the_connector_shards_match_the_workflow(self) -> None:
        text = (WORKFLOWS / "integration-tests.yml").read_text()
        listed = {
            f"connectors-{n}": tuple(markers.split(" or "))
            for n, markers in re.findall(r'CONN_SHARD_(\d): "([^"]+)"', text)
        }
        self.assertEqual(listed, pc.CONNECTOR_SHARDS)

    def test_it_all_runs_the_same_shards_the_rules_know(self) -> None:
        text = (WORKFLOWS / "integration-tests.yml").read_text()
        it_all = re.search(r"'it-all'\) && '(\[[^']+\])'", text)
        self.assertIsNotNone(it_all)
        self.assertEqual(json.loads(it_all.group(1)), list(pc.IT_SHARDS))

    def test_every_connector_test_folder_named_exists(self) -> None:
        for name in {*pc.CONNECTOR_TEST_MARKERS, *pc.CONNECTOR_TESTS_ALSO_RUN}:
            self.assertTrue((IT / "connectors" / name).is_dir(), name)

    def test_a_listed_connector_folder_is_imported_only_where_its_shards_cover(self) -> None:
        allowed = ("app/agents/actions/", "app/agents/tools/", "app/migrations/", *(c.removeprefix("backend/python/") + "/" for c in pc.CONNECTOR_CORE))
        python = ROOT / "backend" / "python"
        checked = 0
        for path in APP.rglob("*.py"):
            rel = path.relative_to(python).as_posix()
            package = ".".join(path.relative_to(python).parent.parts)
            mine = _connector_folder(rel)
            for module in _imports(path, package):
                name = _connector_folder(module.replace(".", "/") + "/x")
                if name is None or name == mine or name not in pc.CONNECTOR_CODE_MARKERS:
                    continue
                checked += 1
                covers = {"core"} | pc._shards_of(pc.CONNECTOR_CODE_MARKERS[name])
                with self.subTest(importer=rel, imports=name):
                    if mine is None:
                        self.assertTrue(rel.startswith(allowed), "imported by product code: leave it unlisted")
                    else:
                        importer = pc.CONNECTOR_CODE_MARKERS.get(mine)
                        self.assertIsNotNone(importer, f"{mine} runs every shard, so {name} must too")
                        self.assertLessEqual({"core"} | pc._shards_of(importer), covers)
        self.assertGreater(checked, 100)

    def test_a_change_to_any_suite_file_runs_every_shard_that_executes_it(self) -> None:
        executing = _shards_executing_each_file()
        self.assertGreater(sum(1 for shards in executing.values() if shards), 300)
        # A case the walk must see: an import through another connector folder and helper/.
        s3_helper = IT / "connectors" / "s3" / "s3_storage_helper.py"
        self.assertEqual(executing[s3_helper], {"connectors-1", "connectors-5", "core"})
        for path, needed in sorted(executing.items()):
            rel = path.relative_to(ROOT).as_posix()
            with self.subTest(path=rel):
                self.assertLessEqual(needed, pc._integration_shards_for(rel))

    def test_a_change_to_connector_or_backend_test_code_runs_every_shard_whose_suites_import_it(self) -> None:
        checked = 0
        for path, needed in _shards_executing_each_file().items():
            if not needed:
                continue
            for module in _imports(path, ""):
                if module.startswith("app."):
                    target = "backend/python/" + module.replace(".", "/") + "/x"
                    if _connector_folder(target.removeprefix("backend/python/")) is None:
                        continue
                elif module.startswith("tests."):
                    target = "backend/python/" + module.replace(".", "/") + ".py"
                else:
                    continue
                checked += 1
                with self.subTest(importer=path.relative_to(ROOT).as_posix(), imports=module):
                    self.assertLessEqual(needed, pc._integration_shards_for(target))
        self.assertGreater(checked, 10)


# conftest.py puts these folders on sys.path, so their modules import by bare name.
# Many test files add other folders at runtime, so a name these leave unresolved
# is matched against every file of that name (see resolve below).
_BARE_IMPORT_FOLDERS = ("helper", "sample-data")
# Top-level names the suite imports from installed packages, never from its own files.
_THIRD_PARTY = set(sys.stdlib_module_names) | {"pytest", "app", "tests", "pipeshub_client", "httpx", "requests", "yaml"}
_TEST_FILE = re.compile(r"(?:integration_test_.*|test_.*|.*_test)\.py\Z")
_EXECUTING: dict[Path, set[str]] = {}


def _testpaths() -> set[str]:
    block = (IT / "pytest.ini").read_text().split("testpaths =", 1)[1].split("\n\n", 1)[0]
    return {line.strip() for line in block.splitlines() if line.strip() and not line.lstrip().startswith("#")}


def _shards_executing_each_file() -> dict[Path, set[str]]:
    """For each file in integration-tests, the shards that run a test importing it
    (directly or through other modules), or under it when it is a conftest.py."""
    if _EXECUTING:
        return _EXECUTING
    files = [p for p in IT.rglob("*.py") if ".venv" not in p.parts and "node_modules" not in p.parts]
    modules: dict[str, Path] = {}
    for path in files:
        parts = [part.replace("-", "_") for part in path.relative_to(IT).with_suffix("").parts]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if parts:
            modules[".".join(parts)] = path
            if path.relative_to(IT).parts[0] in _BARE_IMPORT_FOLDERS and len(parts) > 1:
                modules[".".join(parts[1:])] = path

    # Each dotted suffix of every module name, so `import response_validator`
    # finds response-validation/helper/response_validator.py however that folder
    # reached sys.path. A suffix several files share links to all of them.
    by_suffix: dict[str, set[Path]] = {}
    for name, path in modules.items():
        parts = name.split(".")
        for i in range(len(parts)):
            by_suffix.setdefault(".".join(parts[i:]), set()).add(path)

    def resolve(path: Path) -> set[Path]:
        package = ".".join(part.replace("-", "_") for part in path.relative_to(IT).parent.parts)
        found = set()
        for module in _imports(path, package):
            while module:
                if module in modules:
                    found.add(modules[module])
                    break
                if module in by_suffix and module.split(".")[0] not in _THIRD_PARTY:
                    found |= by_suffix[module]
                    break
                module = module.rpartition(".")[0]
        return found

    deps = {path: resolve(path) for path in files}
    marker = re.compile(r"pytest\.mark\.(\w+)")
    collected = _testpaths() - {"unit"}
    executing: dict[Path, set[str]] = {path: set() for path in files}
    for test in files:
        if not _TEST_FILE.match(test.name) or test.relative_to(IT).parts[0] not in collected:
            continue
        text = test.read_text(encoding="utf-8", errors="ignore")
        runs_on = {pc._SHARD_OF[m] for m in marker.findall(text) if m in pc._SHARD_OF} or {"core"}
        todo = [test] + [folder / "conftest.py" for folder in (test.parent, *test.parent.parents) if folder == IT or IT in folder.parents]
        seen: set[Path] = set()
        while todo:
            path = todo.pop()
            if path in seen or path not in deps:
                continue
            seen.add(path)
            todo.extend(deps[path])
        for path in seen:
            executing[path] |= runs_on
    _EXECUTING.update(executing)
    return _EXECUTING

class TestLoadtestJob(unittest.TestCase):
    """The load-test harness's tests run on a pull request that changes the harness."""

    def test_installer_macos_output(self) -> None:
        for path in ("install.sh", "deployment/docker-compose/install.sh", "deployment/docker-compose/docker-compose.yml",
                     "deployment/docker-compose/tests/installer_day2_test.sh",
                     "deployment/docker-compose/tests/roomy_mac.sh",
                     "deployment/docker-compose/scripts/pipeshub-compose.sh", ".github/workflows/main.yml"):
            self.assertIn("installer_macos", runs(path), path)
        for path in ("deployment/helm/pipeshub-ai/values.yaml", "deployment/docker-compose/tests/pg_fault_soak_guard_test.sh",
                     "backend/python/app/main.py"):
            self.assertNotIn("installer_macos", runs(path), path)
        jobs = yaml.safe_load((ROOT / ".github/workflows/main.yml").read_text(encoding="utf-8"))["jobs"]
        self.assertEqual(jobs["changes"]["outputs"]["installer_macos"], "${{ steps.changes.outputs.installer_macos }}")
        self.assertIn("needs.changes.outputs.installer_macos == 'true'", jobs["installer-macos"]["if"])

    def test_loadtest_output(self) -> None:
        self.assertIn("loadtest", runs("loadtest/lt/soak.py"))
        self.assertIn("loadtest", runs("loadtest/tests/test_series.py"))
        for path in (
            "backend/python/requirements/tools.lock",
            "backend/python/requirements/build.lock",
            "deployment/process_monitor.sh",
            "scripts/assert_no_skips.py",
        ):
            self.assertIn("loadtest", runs(path), path)
        self.assertNotIn("loadtest", runs("docs/logging.md"))
        self.assertNotIn("loadtest", runs("backend/nodejs/apps/src/libs/errors/backend-error.ts"))

    def test_main_workflow_runs_the_job_the_way_the_other_guarded_jobs_do(self) -> None:
        workflow = _workflow("main.yml")
        job = workflow["jobs"]["loadtest-tests"]
        # Skipped when nothing it tests changed, or once it has passed on the pull request (rerun-gate.yml).
        self.assertEqual(job["if"], "needs.changes.outputs.loadtest == 'true' && "
                                    """!contains(needs.rerun-gate.outputs.passed, '"loadtest-tests"')""")
        self.assertEqual(workflow["jobs"]["changes"]["outputs"]["loadtest"], "${{ steps.changes.outputs.loadtest }}")
        steps = "\n".join(str(step.get("run", "")) for step in job["steps"])
        # The install goes through the hashed tools lock, not a bare pip install (supply_chain.py PY-INSTALL).
        self.assertIn("PYTHON=python3 backend/python/requirements/install.sh tools", steps)
        self.assertNotIn("pip install", steps)
        # The case list is written before the run and compared after it; no count is pinned.
        self.assertIn("assert_no_skips.py --collect", steps)
        self.assertIn("--collected", steps)
        default = [str(st.get("run", "")) for st in job["steps"] if "loadtest.collected" in str(st.get("run", ""))]
        self.assertTrue(default and not any("--min-tests" in run for run in default), "no count is pinned on the default step")
        self.assertIn("-m 'not docker'", steps)
        self.assertTrue(any(step.get("env", {}).get("LT_SOAK_LIVE") == "1" for step in job["steps"]))

    def test_the_action_lists_the_output(self) -> None:
        action = yaml.safe_load((ROOT / ".github/actions/pr-changes/action.yml").read_text())
        self.assertIn("loadtest", action["outputs"])

    def test_verify_lists_the_suite_without_docker(self) -> None:
        text = (ROOT / "scripts" / "verify.sh").read_text()
        self.assertIn('run python "load-test harness tests"', text)
        self.assertIn("-m 'not docker'", text)


if __name__ == "__main__":
    unittest.main()
