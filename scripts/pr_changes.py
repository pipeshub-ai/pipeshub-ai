#!/usr/bin/env python3
"""Say which CI checks a pull request's changed files can affect.

Each workflow asks this script (through .github/actions/pr-changes) and runs
only the jobs whose code changed: a Node-only change skips the Python unit
shards and the Python backend-matrix suites, and a Markdown-only change skips
the browser smoke test. The integration suite's shards are picked the same way,
from which connector or test folder a change touches.

Every event other than a pull request (a push to main, the schedule, a manual
run, a workflow_call from another workflow) runs everything, so whatever a
pull request skipped is still checked on main. A change to this script or its
action also runs everything, so a mistake in the rules shows up at once.

Run: python3 scripts/pr_changes.py --files changed.txt   (one path per line)
     python3 scripts/pr_changes.py --all
Test: python3 -m unittest discover -s scripts -p 'test_*.py'
"""

from __future__ import annotations

import argparse
import os
import posixpath
import re
import sys
from collections.abc import Iterable

# The pull request files API lists at most this many; a longer list is cut off.
FILES_API_LIMIT = 3000

PYTHON = "backend/python"
INTEGRATION = f"{PYTHON}/tests/integration"

# A change here runs every check.
EVERYTHING = (
    "scripts/pr_changes.py",
    "scripts/extra-connector-roots.txt",
    ".github/actions/pr-changes/**",
)

# Files nothing runs or builds from. A pull request made only of these runs
# none of the checks below.
DOCS = (
    "**/*.md",
    "**/*.mdx",
    "docs/**",
    "changelog/**",
    "LICENSE*",
    ".github/dependabot.yml",
    ".github/ISSUE_TEMPLATE/**",
    ".github/PULL_REQUEST_TEMPLATE*",
    ".github/CODEOWNERS",
)

NODE_APP = (
    "backend/nodejs/apps/src/**",
    "backend/nodejs/apps/tests/**",
    "backend/nodejs/apps/package.json",
    "backend/nodejs/apps/package-lock.json",
    "backend/nodejs/apps/tsconfig*.json",
    "backend/nodejs/apps/.mocharc.yaml",
    "backend/nodejs/apps/.c8rc.json",
    # The route inventory check (scripts/route-inventory/generate.ts --check) and the file it keeps current.
    "backend/nodejs/apps/scripts/route-inventory/**",
    "integration-tests/helper/node_routes.json",
)

PYTHON_APP = (
    f"{PYTHON}/app/**",
    # The agent harness's packages beside app/ (the kernel, the engine adapters).
    f"{PYTHON}/harness_core/**",
    f"{PYTHON}/harness_engines/**",
    f"{PYTHON}/tests/**",
    f"{PYTHON}/pyproject.toml",
    f"{PYTHON}/requirements/**",
    f"{PYTHON}/pytest.ini",
    f"{PYTHON}/.coveragerc",
    # Generated from app/config/file_types.py: the Python parity test is what catches a hand edit.
    "backend/nodejs/apps/src/modules/storage/mimetypes/file-types.generated.ts",
    # The token shapes Node mints: the Python principal-kind tests read them.
    "backend/nodejs/apps/tests/modules/oauth_provider/fixtures/minted-token-shapes.json",
    # The request filters' roles, limits and shared case table: the Python parity tests read them
    # (test_people_filter_contract.py, test_person_roles_contract.py, test_filter_schema.py).
    "backend/nodejs/apps/src/libs/validators/person-roles.ts",
    "backend/nodejs/apps/src/libs/validators/request-filters.ts",
    "backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml",
    "backend/nodejs/apps/src/modules/mcp/entity.tools.ts",
    "backend/nodejs/apps/src/modules/enterprise_search/validators/es_validators.ts",
    "backend/nodejs/apps/tests/contract/people-filter-cases.json",
    # The names Node keeps a suggested dashboard private by: the Python test compares them with the tools'
    # (tests/unit/harness/test_dashboards_tools.py).
    "backend/nodejs/apps/src/modules/agent-harness/domain/dashboard-proposals.ts",
    "backend/nodejs/apps/src/modules/agent-harness/domain/node-capabilities.ts",
    "backend/nodejs/apps/src/modules/agent-harness/projection/frames.ts",
    # Where local storage keeps a mount's files: the Python storage search must resolve the same folder
    # (test_storage_search_mount_root.py reads both tables).
    "backend/nodejs/apps/tests/modules/storage/providers/local-mount-path.cases.json",
    "backend/nodejs/apps/tests/modules/storage/providers/local-mount-path.generated.json",
)

PYTHON_PACKAGING = (f"{PYTHON}/pyproject.toml", f"{PYTHON}/pytest.ini", f"{PYTHON}/requirements/**")
COMPOSE = "deployment/docker-compose"

# Checks decided by path alone.
CHECKS: dict[str, tuple[str, ...]] = {
    # unit-test.yml
    "node_unit": NODE_APP
    + (
        # scopes.config.test.ts reads the shipped MCP_SCOPES list from every env template and Compose file.
        "backend/env.template",
        f"{COMPOSE}/env.template",
        f"{COMPOSE}/**/*.yml",
        # backend/db/versions: the Node epoch tests (doc-store-epochs.test.ts) read the migration files, and two Node tests read the surface snapshot.
        "backend/db/versions/**",
        "backend/db/surface.snapshot.txt",
        # contract-vectors.test.ts reads a dashboard definition's vectors.
        "contracts/dashboards/**",
        # Cases the Node and Python tests both run.
        "contracts/custom-source/**",
        ".github/workflows/unit-test.yml",
    ),
    "python_unit": PYTHON_APP
    + (
        # test_contract_vectors.py reads a dashboard definition's schemas and vectors.
        "contracts/dashboards/**",
        # A frontend file a Python unit test checks against the API
        # (test_knowledge_hub_sort_matches_spec.py): changed alone, it must still run.
        "frontend/app/(main)/knowledge-base/sort-fields.json",
        # test_wait_reason_writers.py reads the markers the UI matches reasons on.
        "frontend/lib/utils/wait-reason.ts",
        "frontend/lib/utils/rate-limit-pause.ts",
        "scripts/unit_shards.py",
        "scripts/unit_shard_durations.json",
        # Installs LibreOffice and Tesseract in the Python unit job.
        ".github/actions/apt-packages/**",
        # The core shard runs the key-value access map test (backend/db/tests/test_kv_access_map.py): changed alone, it must still run.
        "backend/db/tests/test_kv_access_map.py",
        # The engine image and licence tooling whose tests the Python unit job runs.
        "scripts/engines/**",
        # test_knob_passthrough.py reads these; capacity_blank_env_test.sh runs in the services shard.
        f"{COMPOSE}/docker-compose.yml",
        f"{COMPOSE}/env.template",
        # test_janitor_switch_passthrough.py reads what the guides promise, the other Compose files and the chart.
        "docs/agent-harness-v2/guides/**",
        f"{COMPOSE}/beta/*.yml",
        f"{COMPOSE}/hot-reload/*.yml",
        "deployment/helm/pipeshub-ai/README.md",
        "deployment/helm/pipeshub-ai/templates/_helpers.tpl",
        # test_compose_matrix.py renders every Compose file the guide's table lists (test_compose_parsing_overlay.py
        # reads the parsing overlay too).
        f"{COMPOSE}/docker-compose*.yml",
        # test_sec_d_store_auth.py checks the ports the test stacks publish.
        f"{COMPOSE}/integration/docker-compose.integration.*.yml",
        "integration-tests/harness/fault/docker-compose.yml",
        f"{COMPOSE}/ADVANCED_DEPLOYMENT.md",
        f"{COMPOSE}/caddy/**",
        f"{COMPOSE}/tests/capacity_blank_env_test.sh",
        "deployment/helm/pipeshub-ai/templates/deployment.yaml",
        "deployment/helm/pipeshub-ai/values.yaml",
        "deployment/process_monitor.sh",
        # test_wrapper_parity.py runs the Neo4j memory wrapper and compares the Helm chart's copy of it.
        "deployment/neo4j/**",
        "deployment/docker-compose/neo4j/**",
        "deployment/helm/pipeshub-ai/files/neo4j-memory-entrypoint.sh",
        # test_pipe_readers_under_pipefail.py reads the root installer and every deployment shell script.
        "install.sh",
        "deployment/**/*.sh",
        "contracts/custom-source/**",
        ".github/workflows/unit-test.yml",
    ),
    # main.yml
    # The load-test harness's own tests (loadtest-tests job). scripts/assert_no_skips.py is the guard it runs under.
    "loadtest": (
        "loadtest/**",
        "scripts/assert_no_skips.py",
        "backend/python/requirements/install.sh",
        "backend/python/requirements/tools.in",
        # What `install.sh tools` installs, and the supervisor whose spawn lines the process classifier is tested against.
        "backend/python/requirements/tools.lock",
        "backend/python/requirements/build.lock",
        "deployment/process_monitor.sh",
        ".github/workflows/main.yml",
    ),
    # The installer on macOS (bash 3.2, BSD tools). What its suites read, without the rest of deployment/: few macOS
    # runners run at a time.
    "installer_macos": (
        "install.sh",
        f"{COMPOSE}/*.sh",
        f"{COMPOSE}/scripts/*.sh",
        f"{COMPOSE}/*.yml",
        f"{COMPOSE}/env.template",
        f"{COMPOSE}/ADVANCED_DEPLOYMENT.md",
        f"{COMPOSE}/tests/installer_test.sh",
        f"{COMPOSE}/tests/installer_day2_test.sh",
        f"{COMPOSE}/tests/engines_installer_test.sh",
        f"{COMPOSE}/tests/offline_bundle_test.sh",
        f"{COMPOSE}/tests/in_terminal.py",
        f"{COMPOSE}/tests/roomy_mac.sh",
        ".github/workflows/main.yml",
    ),
    "frontend": (
        "frontend/**",
        # What the server answers for a stored report, which the page's test draws
        "backend/python/tests/unit/modules/dashboards/stored_reports/**",
        ".github/workflows/main.yml",
    ),
    "node_build": ("backend/nodejs/**", ".github/workflows/main.yml"),
    # codeql.yml, one per language it analyses
    "codeql_python": ("**/*.py", "**/pyproject.toml", ".github/workflows/codeql.yml"),
    "codeql_javascript": (
        "**/*.js",
        "**/*.jsx",
        "**/*.mjs",
        "**/*.cjs",
        "**/*.ts",
        "**/*.tsx",
        "**/package.json",
        "**/package-lock.json",
        ".github/workflows/codeql.yml",
    ),
    "codeql_actions": (".github/workflows/**", ".github/actions/**"),
}

# The Node code the storage job starts (tests/support/storage-it-server.ts and
# what it requires) and the packages it installs.
STORAGE_NODE = (
    "backend/nodejs/apps/src/modules/storage/**",
    "backend/nodejs/apps/src/libs/middlewares/**",
    # The storage server reads and writes its documents through these.
    "backend/nodejs/apps/src/libs/repositories/**",
    "backend/nodejs/apps/src/libs/utils/**",
    "backend/nodejs/apps/src/libs/keyValueStore/**",
    "backend/nodejs/apps/src/libs/services/authtoken.service.ts",
    "backend/nodejs/apps/src/libs/services/keyValueStore.service.ts",
    "backend/nodejs/apps/src/libs/services/logger.service.ts",
    "backend/nodejs/apps/src/libs/services/mongo.service.ts",
    "backend/nodejs/apps/tests/support/**",
    "backend/nodejs/apps/package.json",
    "backend/nodejs/apps/package-lock.json",
    "backend/nodejs/apps/tsconfig.json",
    "backend/nodejs/apps/tsconfig.test.json",
    # The document write state the storage server keeps (its unit of work, errors and
    # org context), and the model and itest that prove it.
    "backend/nodejs/apps/src/libs/db/uow.ts",
    "backend/nodejs/apps/src/libs/errors/storage.errors.ts",
    "backend/nodejs/apps/src/libs/context/**",
    "backend/nodejs/apps/tests/storage/fingerprint-model/**",
    "backend/nodejs/apps/tests/stores/storage-fingerprint.itest.ts",
)


# Test helpers outside tests/integration that the integration suites import.
# test_pr_changes.py walks those imports and fails when this list misses one.
INTEGRATION_HELPERS = (
    f"{PYTHON}/tests/conftest.py",
    f"{PYTHON}/tests/support/**",
    f"{PYTHON}/tests/unit/attempt_start.py",
    f"{PYTHON}/tests/unit/agents/adapter/conftest.py",
    f"{PYTHON}/tests/unit/agents/adapter/support/scripted_transport.py",
    f"{PYTHON}/tests/unit/agents/actions/knowledge_graph/policy_fakes.py",
    f"{PYTHON}/tests/unit/connectors/sources/localKB/push/bodies.py",
    f"{PYTHON}/tests/unit/connectors/sources/localKB/push/fake_storage.py",
    f"{PYTHON}/tests/unit/connectors/sources/localKB/push/image_harness.py",
    f"{PYTHON}/tests/unit/connectors/api/test_router_update_config.py",
    f"{PYTHON}/tests/unit/connectors/sources/test_connector_workflow_integration.py",
    f"{PYTHON}/tests/unit/connectors/sources/test_salesforce_field_security.py",
    f"{PYTHON}/tests/unit/connectors/sources/test_salesforce_files_follow_their_record.py",
    f"{PYTHON}/tests/unit/connectors/sources/test_salesforce_private_files.py",
    f"{PYTHON}/tests/unit/connectors/sources/test_salesforce_restored_items.py",
    f"{PYTHON}/tests/unit/connectors/attributes/cases.py",
    f"{PYTHON}/tests/unit/connectors/attributes/conformance.py",
    f"{PYTHON}/tests/unit/connectors/attributes/fakes.py",
    f"{PYTHON}/tests/unit/connectors/attributes/github_world.py",
    f"{PYTHON}/tests/unit/connectors/attributes/notion_world.py",
    f"{PYTHON}/tests/unit/connectors/attributes/salesforce_world.py",
    f"{PYTHON}/tests/unit/connectors/attributes/zendesk_world.py",
    f"{PYTHON}/tests/unit/connectors/sources/atlassian/jira/test_custom_attributes_golden.py",
    f"{PYTHON}/tests/unit/services/graph_db/attr_rev_writers.py",
    f"{PYTHON}/tests/unit/services/janitor/support.py",
    # The source-account stand-in the file connectors' builders need, shared with their real-store read-back.
    f"{PYTHON}/tests/unit/connectors/sources/microsoft/source_accounts_stub.py",
    # The GitLab re-index migration's fakes, shared with its real-store test.
    f"{PYTHON}/tests/unit/migrations/test_gitlab_system_notes_requeue.py",
    f"{PYTHON}/tests/unit/modules/entity_resolution/conftest.py",
    f"{PYTHON}/tests/unit/modules/indexing/test_entity_index_rebuild.py",
    f"{PYTHON}/tests/unit/modules/indexing/sweep_world.py",
    f"{PYTHON}/tests/unit/modules/record_metadata/projection_world.py",
    f"{PYTHON}/tests/unit/agent_loop_lib/sandbox/live_fakes.py",
    f"{PYTHON}/tests/unit/modules/pipeline/fakes.py",
    # The people filter oracle: the graph suites write its worlds through each store.
    f"{PYTHON}/tests/unit/modules/retrieval/people_*.py",
    # The dashboard worlds and their reference: test_dashboard_tiles_real_backends.py writes them to each store.
    f"{PYTHON}/tests/unit/modules/dashboards/*.py",
    f"{PYTHON}/tests/unit/modules/retrieval/record_query_reference/*.py",
    # The record-query catalog doubles the Redis confirm suite drives (tests/integration/kv/test_catalog_confirm_redis_it.py).
    f"{PYTHON}/tests/unit/modules/retrieval/test_record_query_attributes.py",
    f"{PYTHON}/tests/unit/modules/retrieval/record_query_reference/**",  # the reference worlds a graph store is asked about
    f"{PYTHON}/tests/unit/modules/dashboards/**",
    # The tickets of the dashboards journeys, which graph_db/test_dashboards_e2e_seed_real_backends.py writes to the stores.
    "deployment/e2e/seed_dashboards.py",
    # Imported as ``from tests.<package> import <module>``, a form the rule test did not follow.
    f"{PYTHON}/tests/permissions/test_explain.py",
    f"{PYTHON}/tests/permissions/test_record_index_parity.py",
    f"{PYTHON}/tests/permissions/test_stamp_graph_stores.py",
    f"{PYTHON}/tests/permissions/test_subtree_query_real_graph.py",
    f"{PYTHON}/tests/unit/agents/actions/knowledge_graph/test_find_records_attributes.py",
    f"{PYTHON}/tests/unit/agents/actions/knowledge_graph/test_find_records_surface.py",
    f"{PYTHON}/tests/unit/agents/actions/knowledge_graph/test_record_query_tool.py",
    f"{PYTHON}/tests/unit/harness/assembly/world.py",
    f"{PYTHON}/tests/unit/modules/attributes/fixtures/v1_store_c2c731c5.py",
    # Imported relatively by the helpers above (``from .index_parity import ...``).
    f"{PYTHON}/tests/permissions/index_parity.py",
    f"{PYTHON}/tests/permissions/log_capture.py",
    f"{PYTHON}/tests/permissions/test_generation_paths.py",
    f"{PYTHON}/tests/permissions/test_scopes_reference_filter.py",
    f"{PYTHON}/tests/unit/modules/transformers/test_entity_vectorstore_delete.py",
    f"{PYTHON}/tests/unit/services/artifact_registry/fakes.py",
    f"{PYTHON}/tests/unit/services/principal_lifecycle/support.py",
    # The resource governor fakes the Redis heavy hand-back suite drives (tests/integration/messaging/test_redis_heavy_handback_it.py).
    f"{PYTHON}/tests/unit/services/messaging/governor_test_helpers.py",
    f"{PYTHON}/tests/unit/services/vector_db/test_strategy_contract.py",
    f"{PYTHON}/tests/unit/modules/record_index/conformance.py",  # the record index writers' shared cases
    f"{PYTHON}/tests/unit/web/qa/lab.py",
    f"{PYTHON}/tests/permissions/graph.py",
    f"{PYTHON}/tests/permissions/model.py",
    f"{PYTHON}/tests/permissions/runner.py",
    f"{PYTHON}/tests/permissions/scenario.py",
    f"{PYTHON}/tests/permissions/mutations.py",
    f"{PYTHON}/tests/permissions/oracle.py",
    f"{PYTHON}/tests/permissions/scope_corpus.py",
    f"{PYTHON}/tests/permissions/serving_corpus.py",
    f"{PYTHON}/tests/permissions/gen/**",
    f"{PYTHON}/tests/permissions/test_scope_projector.py",
    f"{PYTHON}/tests/permissions/scope_layer.py",
    f"{PYTHON}/tests/permissions/stamp_world.py",
    f"{PYTHON}/tests/permissions/store_harness.py",
    f"{PYTHON}/tests/permissions/rewrite_kit.py",
    f"{PYTHON}/tests/permissions/kh_layer.py",
    f"{PYTHON}/tests/permissions/kh_worlds.py",
    f"{PYTHON}/tests/permissions/linked_readers.py",
    f"{PYTHON}/tests/permissions/kh_stub_worlds.py",
    f"{PYTHON}/tests/permissions/limit_reach.py",
    f"{PYTHON}/tests/permissions/pinned_scope.py",
    f"{PYTHON}/tests/permissions/test_access_limit_flip.py",
    f"{PYTHON}/tests/permissions/test_access_limit_nobody_gains.py",
    f"{PYTHON}/tests/permissions/test_access_limit_reach.py",
    f"{PYTHON}/tests/permissions/test_app_level_search_every_path.py",
    f"{PYTHON}/tests/permissions/test_app_level_read_scale.py",
    # The connector gate cost test (tests/integration/connector_gate_cost) reuses the permission suite's stores and worlds.
    f"{PYTHON}/tests/permissions/conftest.py",
    f"{PYTHON}/tests/permissions/layers.py",
    f"{PYTHON}/tests/permissions/test_connector_gate_by_org.py",
    f"{PYTHON}/tests/unit/services/cache/test_accessible_records_cache.py",
    f"{PYTHON}/tests/cleanup_contract/**",
    f"{PYTHON}/tests/permissions/scenarios/**",
    # What the custom source suites (tests/integration/graph_db/test_custom_source_*.py) share with the unit and permission tests.
    f"{PYTHON}/tests/permissions/custom_source_door.py",
    f"{PYTHON}/tests/unit/connectors/sources/custom_source/test_attributes.py",
    f"{PYTHON}/tests/unit/connectors/sources/custom_source/upload_fakes.py",
    f"{PYTHON}/tests/unit/services/messaging/test_record_handler.py",
    f"{PYTHON}/tests/unit/services/vector_db/test_collection_registry.py",
    # The synthetic world generator (tests/integration/graph_db/postgres/test_worldgen_pg.py).
    f"{PYTHON}/tests/worldgen/**",
    # The harness lanes the integration suites drive (the durable stack, the tool matrix, the egress stack).
    f"{PYTHON}/tests/harness_replay/search.py",
    f"{PYTHON}/tests/harness_replay/world.py",
    f"{PYTHON}/tests/unit/agent_loop_lib/sandbox/contract/conftest.py",
    f"{PYTHON}/tests/unit/harness/access/budget_node.py",
    f"{PYTHON}/tests/unit/harness/access/support.py",
    f"{PYTHON}/tests/unit/harness/credentials/binding_support.py",
    f"{PYTHON}/tests/unit/harness/credentials/support.py",
    f"{PYTHON}/tests/unit/harness/credentials/test_binding_migration.py",
    f"{PYTHON}/tests/unit/harness/engines/durable_stack.py",
    f"{PYTHON}/tests/unit/harness/engines/lane_releases.py",
    f"{PYTHON}/tests/unit/harness/engines/matrix/assembly.py",
    f"{PYTHON}/tests/unit/harness/engines/matrix/org.py",
    f"{PYTHON}/tests/unit/harness/engines/matrix/services.py",
    f"{PYTHON}/tests/unit/harness/engines/matrix/vendors.py",
    f"{PYTHON}/tests/unit/harness/engines/real_stack.py",
    f"{PYTHON}/tests/unit/harness/gateway/binding_keys.py",
    f"{PYTHON}/tests/unit/harness/sandbox_broker/conftest.py",
    f"{PYTHON}/tests/unit/harness/sandbox_broker/egress_stack.py",
    f"{PYTHON}/tests/unit/harness/test_node_journal_contract.py",
    f"{PYTHON}/tests/unit/harness/tool_identity/support.py",
)

# backend-matrix.yml's Python suites. Their tests import more than their own
# directories: the shared tests/conftest.py loads the graph, messaging and vector
# packages, and through them most of app/. So once the workflow starts (its
# trigger paths list what the suites cover), any change to app/, the integration
# tests or the helpers they import runs every suite; only a change outside Python
# (Node, frontend, docs) skips them, since none of them runs Node.
MATRIX_PYTHON = (
    f"{PYTHON}/app/**",
    f"{PYTHON}/harness_core/repos/**",  # the git primitives of the GitHub connector's git mode (also in the workflow's trigger paths)
    f"{INTEGRATION}/**",
    f"{COMPOSE}/integration/docker-compose.integration.messaging.yml",
    f"{COMPOSE}/integration/docker-compose.integration.vector-db.yml",
    f"{COMPOSE}/integration/docker-compose.integration.graph-db.yml",
    f"{COMPOSE}/integration/docker-compose.integration.kv.yml",
    ".github/workflows/backend-matrix.yml",
    # Which test files each suite runs.
    "scripts/integration_discovery.py",
    "scripts/graph_shards.py",
    "scripts/gitlab_shards.py",
) + INTEGRATION_HELPERS + PYTHON_PACKAGING

for _suite in ("messaging", "vector", "kv", "graph", "gitlab"):
    CHECKS[f"matrix_{_suite}"] = MATRIX_PYTHON
# The kv suite also runs the Node key-value service against the same stores (tests/integration/kv/test_kv_cross_language.py).
CHECKS["matrix_kv"] = (
    *MATRIX_PYTHON,
    "backend/nodejs/apps/src/libs/services/keyValueStore.service.ts",
    "backend/nodejs/apps/src/libs/keyValueStore/**",
    "backend/nodejs/apps/src/libs/encryptor/**",
    "backend/nodejs/apps/tests/helpers/kv-cross-language-driver.ts",
    "backend/nodejs/apps/package.json",
    "backend/nodejs/apps/package-lock.json",
)
# The storage job runs the Python storage tests against the Node storage server.
CHECKS["matrix_storage"] = MATRIX_PYTHON + STORAGE_NODE

# unit-test.yml's Redis Cluster job. Its Python suite loads most of app/ through
# the shared conftest and imports the messaging integration scenarios, and its
# Node step runs the whole Node suite with REDIS_MODE=cluster, which is what
# catches a unit test that reads the ambient mode. So it runs on any backend
# change the unit tests run on.
CHECKS["redis_cluster"] = (
    NODE_APP
    + PYTHON_APP
    + (
        f"{COMPOSE}/integration/docker-compose.integration.redis-cluster.yml",
        ".github/workflows/unit-test.yml",
    )
)

# unit-test.yml's sandbox-live job: builds the sandbox image and runs the
# Docker-marked tests against a real daemon, which the unit shards skip.
CHECKS["sandbox_live"] = (
    f"{PYTHON}/app/agent_loop_lib/sandbox/**",
    f"{PYTHON}/app/sandbox/**",
    f"{PYTHON}/tests/unit/agent_loop_lib/sandbox/test_docker_live.py",
    f"{PYTHON}/tests/unit/sandbox/test_docker_proxy_live.py",
    "deployment/sandbox/**",
    ".github/workflows/unit-test.yml",
)

# integration-tests.yml's helper unit tests (mocks only). The shards run them
# first; a pull request that runs no shard runs them in a job of their own.
CHECKS["integration_helpers"] = (
    "integration-tests/**",
    ".github/workflows/integration-tests.yml",
)

# Checks that run for any change outside DOCS: they exercise the whole product.
ANY_CODE = ("e2e_smoke",)

NAMES = tuple(CHECKS) + ANY_CODE

# CodeQL's language for each codeql_* check, in the order codeql.yml lists them.
CODEQL_LANGUAGES = {
    "codeql_actions": "actions",
    "codeql_javascript": "javascript-typescript",
    "codeql_python": "python",
}


IT_WORKFLOW = ".github/workflows/integration-tests.yml"

# The connector shards' markers, as CONN_SHARD_1 .. CONN_SHARD_6 in
# integration-tests.yml list them (test_pr_changes.py checks the two agree).
CONNECTOR_SHARDS = {
    "connectors-1": (
        "nextcloud", "bookstack", "bookstack_sim", "mariadb", "minio", "web", "local_fs", "local_fs_sim",
    ),
    "connectors-2": (
        "jira", "azure_files", "smb", "outlook", "gmail_workspace", "gmail_individual", "zammad_sim",
    ),
    "connectors-3": ("notion", "confluence", "gcs", "zammad", "sharepoint_sim", "postgres"),
    "connectors-4": ("azure_blob", "rss", "servicenow_sim", "gitlab_sim", "salesforce"),
    "connectors-5": ("google_drive_workspace", "s3", "github_teams_sim"),
    "connectors-6": ("linear_sim", "drupal_wiki_sim", "zoom_sim", "zendesk_sim"),
}
# The shards a pull request can run, in the workflow's order. Each one waits for
# an approval and then takes about three hours, so these rules save the most.
IT_SHARDS = (*CONNECTOR_SHARDS, "core", "demo", "parsing_page_ocr")
_SHARD_OF = {marker: shard for shard, markers in CONNECTOR_SHARDS.items() for marker in markers}
_SHARD_OF["demo"] = "demo"
_SHARD_OF["parsing_page_ocr"] = "parsing_page_ocr"

# What only the page OCR shard (and, for the parsers folder, core) runs: the fake model provider the shard points the
# app at, and the journeys and PDFs that use it. The fake provider lives under perf/, so this comes before IT_NO_STACK.
IT_PAGE_OCR = (
    "integration-tests/perf/fake_ai/**",
    "integration-tests/parsers/test_parsing_service_page_ocr.py",
    "integration-tests/parsers/fixtures/*.pdf",
    "deployment/docker-compose/integration/docker-compose.integration.fake-ai.yml",
)

# Changes no shard builds, starts or collects. integration-tests/unit runs in the
# helper job (and first in every shard); sdk_tests and perf have workflows of
# their own and are outside pytest.ini's testpaths.
IT_NO_STACK = (
    f"{PYTHON}/tests/**",
    "backend/nodejs/apps/tests/**",
    "frontend/**/*.test.ts",
    "frontend/**/*.test.tsx",
    "scripts/test_*.py",
    "scripts/unit_shards.py",
    "scripts/unit_shard_durations.json",
    "integration-tests/unit/**",
    "integration-tests/sdk_tests/**",
    "integration-tests/perf/**",
)
IT_RUNTIME_TREES = (f"{PYTHON}/app/", f"{PYTHON}/tests/evals/", "backend/nodejs/apps/src/", "frontend/", "integration-tests/")
# The suite's own README and other Markdown at its top level, which nothing reads.
IT_SUITE_DOCS = ("integration-tests/*.md",)
# The demo questions' model list, which integration-tests/connectors/demo imports.
IT_DEMO = (f"{PYTHON}/tests/evals/**",)
# Test folders whose tests only the core shard runs and that no other folder
# imports (test_pr_changes.py checks both), the nightly-only folders core still
# collects (a file that fails to import fails every shard, and core shows it),
# and the frontend, whose end-to-end tests run on core.
# response-validation/helper is not in it: the connector suites' graph validators
# import its schema checks.
IT_CORE = tuple(
    f"integration-tests/{folder}/**"
    for folder in (
        "cleanup", "examples", "mcp_package", "parsers", "permissions", "response-validation", "security",
        "resilience", "storage", "ai_agents", "named_entities",
    )
) + ("frontend/**",)
# The desktop app's Local FS code, which the local_fs_sim suite runs headless, and
# what the desktop agent loads it with: the Electron tsconfig and the frontend's packages.
IT_LOCAL_SYNC = (
    "frontend/electron/local-sync/**",
    "frontend/electron/tsconfig.json",
    "frontend/package.json",
    "frontend/package-lock.json",
)


def extra_connector_paths(path: str) -> dict[str, tuple[str, ...]]:
    """Optional extra connector roots for downstream builds, read from ``path`` when it exists: one
    ``root <path>`` (connector code, like app/connectors/sources) or ``core <path>`` (connector framework
    code, like app/connectors/core) per line, repository-relative; blank lines and ``#`` comments skipped.
    Only the paths' shape is checked here: the checks jobs run with only scripts/ checked out, so the folders
    are not on disk (test_pr_changes.py checks that they exist)."""
    out: dict[str, list[str]] = {"root": [], "core": []}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                words = line.split("#", 1)[0].split()
                if not words:
                    continue
                if len(words) != 2 or words[0] not in out:
                    raise SystemExit(f"{path}:{n}: expected 'root <path>' or 'core <path>', got {line.strip()!r}")
                folder = words[1]
                if folder.startswith("/") or ".." in folder.split("/"):
                    raise SystemExit(f"{path}:{n}: {folder!r} must be a repository-relative path without '..'")
                folder = posixpath.normpath(folder)  # ./a/b/ and a//b are a/b
                if folder == ".":
                    raise SystemExit(f"{path}:{n}: {words[1]!r} names no folder")
                out[words[0]].append(folder)
    return {kind: tuple(paths) for kind, paths in out.items()}


_EXTRA = extra_connector_paths(os.path.join(os.path.dirname(os.path.abspath(__file__)), "extra-connector-roots.txt"))

# Connector code: a folder under one of these is that connector's.
CONNECTOR_ROOTS = (
    f"{PYTHON}/app/connectors/sources",
    f"{PYTHON}/app/sources/client",
    f"{PYTHON}/app/sources/external",
    *_EXTRA["root"],
)
# Connector framework code, which starts every connector, so it may import any connector folder. The permission
# readers in ee/ belong to many connectors and import their folders, so they count as framework code too, unless a
# downstream roots file already lists a folder that holds them or lies inside them: that listing decides instead.
_EE_PERMISSION_SYNC = f"{PYTHON}/app/ee/permission_sync"
_EE_LISTED = any(
    f"{_EE_PERMISSION_SYNC}/".startswith(f"{p}/") or f"{p}/".startswith(f"{_EE_PERMISSION_SYNC}/")
    for p in (*_EXTRA["root"], *_EXTRA["core"])
)
CONNECTOR_CORE = (
    f"{PYTHON}/app/connectors/core", *(() if _EE_LISTED else (_EE_PERMISSION_SYNC,)), *_EXTRA["core"]
)
# A folder inside a connector root (a framework folder or another root) would read as a connector named after it.
_LISTED = [("root", r) for r in CONNECTOR_ROOTS] + [("core", c) for c in CONNECTOR_CORE]
for _i, (_kind, _folder) in enumerate(_LISTED):
    for _other_kind, _other in _LISTED[_i + 1:]:
        if f"{_folder}/".startswith(f"{_other}/") or f"{_other}/".startswith(f"{_folder}/"):
            raise SystemExit(
                f"extra-connector-roots.txt: {_kind} {_folder} and {_other_kind} {_other} overlap; list folders that do not nest"
            )
# The markers whose tests exercise each connector folder's code, under any of
# the roots. A change there runs those markers' shards and core, which starts
# every connector and holds the agent tests that call the clients. A folder
# that is not listed, such as one shared by many connectors (http, utils,
# microsoft) or imported by product code outside the connectors (atlassian,
# local_fs, notion, web), runs every shard. An empty tuple is a connector with no
# integration suite, so core alone. test_pr_changes.py checks this list against
# the imports: a listed folder may be imported only from its own markers'
# folders, the agents' actions and tools, the connector registry, and the
# steps in migrations/, which core runs because it starts the service.
CONNECTOR_CODE_MARKERS: dict[str, tuple[str, ...]] = {
    **{
        name: ()
        for name in (
            "airtable", "asana", "bitbucket", "box_personal", "clickhouse", "clickup", "cloudflare_r2", "databricks", "discord",
            "dropbox_individual", "evernote", "freshdesk", "hackernews", "lattice", "linkedin",
            "lumos", "monday", "pagerduty", "posthog", "redshift", "trello", "workday",
        )
    },
    "azure": ("azure_blob", "azure_files"),
    "azure_blob": ("azure_blob",),
    "azure_files": ("azure_files",),
    "bookstack": ("bookstack", "bookstack_sim"),
    # box_sim runs on dispatch only, so a Box code change runs core alone.
    "box": (),
    "cifs": ("smb",),
    "demo": ("demo",),
    # external/bookstack imports external/dropbox.
    "dropbox": ("bookstack", "bookstack_sim"),
    "drupal_wiki": ("drupal_wiki_sim",),
    "gcs": ("gcs",),
    "google_cloud_storage": ("gcs",),
    # The live github, github_teams, gitlab, linear, servicenow, zendesk and google_drive_individual suites run on
    # dispatch only. github_teams_sim tests both GitHub connectors; GitLab's code sync is built on theirs.
    "github": ("github_teams_sim", "gitlab_sim"),
    "github_teams": ("github_teams_sim", "gitlab_sim"),
    "gitlab": ("gitlab_sim",),
    "gitlab_personal": ("gitlab_sim",),
    "google": ("google_drive_workspace", "gmail_workspace", "gmail_individual"),
    # demo/fields.py maps work fields with the Linear, Salesforce and Zendesk connectors' own tables.
    "linear": ("linear_sim", "demo"),
    "minio": ("minio",),
    "s3": ("s3", "minio"),
    "network_share": ("smb",),
    "nextcloud": ("nextcloud",),
    "rss": ("rss",),
    "salesforce": ("salesforce", "demo"),
    "servicenow": ("servicenow_sim",),
    "smb": ("smb",),
    "zammad": ("zammad", "zammad_sim"),
    "zendesk": ("zendesk_sim", "demo"),
    "zoom": ("zoom_sim",),
}
CONNECTOR_TESTS = "integration-tests/connectors"
# A connector test folder's markers, where they differ from its name.
# test_pr_changes.py checks that every test file in a folder carries one of them.
CONNECTOR_TEST_MARKERS: dict[str, tuple[str, ...]] = {
    "bookstack": ("bookstack", "bookstack_sim"),
    # Marked box_sim, which no shard selects: it runs on dispatch only.
    "box": (),
    "jira": ("jira",),
    "drupal_wiki": ("drupal_wiki_sim",),
    # Their live suites (marked servicenow, gitlab, zendesk, github_teams, linear, sharepoint) run on dispatch only, so
    # only the simulator's counts.
    "servicenow": ("servicenow_sim",),
    "gitlab": ("gitlab_sim",),
    "zendesk": ("zendesk_sim",),
    "github_teams": ("github_teams_sim",),
    "linear": ("linear_sim",),
    "sharepoint": ("sharepoint_sim",),
    # Marked github, which no shard selects: github_teams_sim, in the github_teams folder, covers this connector.
    "github_personal": (),
    # Marked google_drive_individual, which no shard selects: a live account, on dispatch only.
    "google_drive_individual": (),
    "zammad": ("zammad", "zammad_sim"),
    "zoom": ("zoom_sim",),
    "gmail": ("gmail_workspace", "gmail_individual"),
    "local_fs": ("local_fs", "local_fs_sim"),
    # Marked cifs, which no shard selects; core still collects the files.
    "cifs": (),
    # Marked snowflake, which no shard selects: it needs a live account.
    "snowflake": (),
    # Marked slack_sim, which no shard selects: it runs on dispatch only.
    "slack": (),
}
# Shards whose suites import a connector test folder's helpers, beyond the
# folder's own: MinIO's tests build on S3's, the live GitHub and GitLab suites use
# Jira's block parser, Gmail and the individual
# Google Drive suite on the workspace Drive suite's helpers, Salesforce on Gmail's
# user helper, and the cleanup tests on core create MinIO, Postgres and S3 connectors.
# jira_sim, google_drive_workspace_sim and the live github, github_teams, gitlab, linear, servicenow, sharepoint and
# zendesk suites run on dispatch only, which the rules count as core.
# test_pr_changes.py follows the suite's imports and fails when this misses one.
CONNECTOR_TESTS_ALSO_RUN: dict[str, tuple[str, ...]] = {
    "github_teams": ("core",),
    "gitlab": ("core",),
    "gmail": ("connectors-4",),
    "google_drive_workspace": ("connectors-2", "core"),
    "jira": ("core",),
    "linear": ("core",),
    "minio": ("core",),
    "postgres": ("core",),
    "s3": ("connectors-1", "core"),
    "servicenow": ("core",),
    "sharepoint": ("core",),
    "zendesk": ("core",),
}

# Markdown under these follows its folder's rule, as it does in the runtime trees.
_CONNECTOR_TREES = tuple(f"{tree}/" for tree in (*CONNECTOR_ROOTS, *CONNECTOR_CORE))
_CONNECTOR_CODE = re.compile("(?:" + "|".join(map(re.escape, CONNECTOR_ROOTS)) + r")/([^/]+)/")
_CONNECTOR_TEST = re.compile(re.escape(CONNECTOR_TESTS) + r"/([^/]+)/")


def _shards_of(markers: Iterable[str]) -> set[str]:
    return {_SHARD_OF[marker] for marker in markers}


def _integration_shards_for(path: str) -> set[str]:
    # Markdown in these trees can be what the code or the tests read (the skill
    # loader's files, the parser fixtures), so it follows its folder's rule.
    if matches(path, DOCS) and (not path.startswith(IT_RUNTIME_TREES + _CONNECTOR_TREES) or matches(path, IT_SUITE_DOCS)):
        return set()
    if matches(path, IT_DEMO):
        return {"demo"}
    if matches(path, IT_PAGE_OCR):
        return {"parsing_page_ocr"}
    if matches(path, IT_NO_STACK) or (path.startswith(".github/workflows/") and path != IT_WORKFLOW):
        return set()
    if code := _CONNECTOR_CODE.match(path):
        markers = CONNECTOR_CODE_MARKERS.get(code.group(1))
        return set(IT_SHARDS) if markers is None else {"core"} | _shards_of(markers)
    if test := _CONNECTOR_TEST.match(path):
        name = test.group(1)
        markers = CONNECTOR_TEST_MARKERS.get(name, (name,) if name in _SHARD_OF else None)
        if markers is None:
            return set(IT_SHARDS)
        return (_shards_of(markers) or {"core"}) | set(CONNECTOR_TESTS_ALSO_RUN.get(name, ()))
    if matches(path, IT_LOCAL_SYNC):
        return {"core"} | _shards_of(("local_fs_sim",))
    if matches(path, IT_CORE) and not path.startswith("integration-tests/response-validation/helper/"):
        return {"core"}
    return set(IT_SHARDS)


def integration_shards(paths: list[str]) -> dict[str, str]:
    """Each integration shard a pull request runs, with the first changed file that made it run."""
    paths = [p.strip() for p in paths if p.strip()]
    if not paths or len(paths) >= FILES_API_LIMIT:
        return {shard: "run everything" for shard in IT_SHARDS}
    for path in paths:
        if matches(path, EVERYTHING):
            return {shard: f"{path} changed" for shard in IT_SHARDS}
    reasons: dict[str, str] = {}
    for path in paths:
        for shard in _integration_shards_for(path):
            reasons.setdefault(shard, path)
    return {shard: reasons[shard] for shard in IT_SHARDS if shard in reasons}


def _pattern(glob: str) -> re.Pattern[str]:
    """``**`` spans directories (and may be empty); ``*`` and ``?`` stay inside one."""
    out = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


_COMPILED: dict[str, re.Pattern[str]] = {}


def matches(path: str, globs: Iterable[str]) -> bool:
    for glob in globs:
        pattern = _COMPILED.get(glob)
        if pattern is None:
            pattern = _COMPILED[glob] = _pattern(glob)
        if pattern.match(path):
            return True
    return False


def everything() -> dict[str, str]:
    return {name: "run everything" for name in NAMES}


def decide(paths: list[str]) -> dict[str, str]:
    """Each check that runs, with the first changed file that made it run."""
    paths = [p.strip() for p in paths if p.strip()]
    if not paths or len(paths) >= FILES_API_LIMIT:
        return everything()
    for path in paths:
        if matches(path, EVERYTHING):
            return {name: f"{path} changed" for name in NAMES}
    reasons: dict[str, str] = {}
    for name, globs in CHECKS.items():
        hit = next((p for p in paths if matches(p, globs)), None)
        if hit is not None:
            reasons[name] = hit
    code = next((p for p in paths if not matches(p, DOCS)), None)
    if code is not None:
        for name in ANY_CODE:
            reasons[name] = code
    return reasons


def codeql_matrix(reasons: dict[str, str]) -> str:
    """The ``include`` list for codeql.yml's matrix: the languages that changed."""
    entries = [
        f'{{"language":"{language}","build-mode":"none"}}'
        for check, language in CODEQL_LANGUAGES.items()
        if check in reasons
    ]
    return "[" + ",".join(entries) + "]"


def _append(path_var: str, text: str) -> None:
    path = os.environ.get(path_var)
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--files", help="a file listing the changed paths, one per line")
    group.add_argument("--all", action="store_true", help="run every check (any event but a pull request)")
    args = parser.parse_args(argv)

    if args.all:
        reasons = everything()
        shards = {shard: "run everything" for shard in IT_SHARDS}
    else:
        with open(args.files, encoding="utf-8") as handle:
            paths = handle.read().splitlines()
        reasons = decide(paths)
        shards = integration_shards(paths)

    outputs = "".join(f"{name}={'true' if name in reasons else 'false'}\n" for name in NAMES)
    outputs += f"codeql_languages={codeql_matrix(reasons)}\n"
    outputs += "integration_shards=[" + ",".join(f'"{shard}"' for shard in shards) + "]\n"
    sys.stdout.write(outputs)
    _append("GITHUB_OUTPUT", outputs)
    lines = ["| Check | Runs | Because |", "|---|---|---|"]
    for name in NAMES:
        why = reasons.get(name)
        lines.append(f"| {name} | {'yes' if why else 'no'} | {why or 'nothing it covers changed'} |")
    for shard in IT_SHARDS:
        why = shards.get(shard)
        lines.append(f"| integration {shard} | {'yes' if why else 'no'} | {why or 'nothing it covers changed'} |")
    _append("GITHUB_STEP_SUMMARY", "### Checks this pull request runs\n\n" + "\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
