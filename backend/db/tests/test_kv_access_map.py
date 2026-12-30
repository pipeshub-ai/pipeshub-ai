"""The key-value keys each service role may read, checked against the code in both directions.

How the map is built: for each service's entry module, the import closure inside ``backend/python/app`` (every ``import app...`` /
``from app... import`` / relative import, lazy ones included), and in it every key the code names: the ``config_node_constants``
members used, and string or f-string literals starting with ``/services/``, ``/migrations/`` or ``state:`` (placeholders become ``x``).
The closure of every entry module is nearly the whole package, so the scan over-approximates what a service reads. For the two roles
whose reads are allow-lists (indexing, kv) every reachable key must therefore be classified by hand: in ``READS`` with the function that
reads it at run time (the grant), or in ``NOT_READ`` with why that service never reads it. The tests then check
- under-grant: every reachable key is classified, and every key in ``READS`` is readable by the role in enforce;
- over-grant: on every key the code names (and the keys under it, and a few made-up ones), the role's matrix answers exactly what
  ``READS`` says, so a new readable key needs a ``READS`` entry and a reader;
- the citations: each ``READS`` reader still reads its key.
connectors and query read every key but the Node API's own (a deny-list): for them the check is that every reachable key is readable
unless it is one of those. Keys built at run time from other values are not seen by the scan.
"""
import ast
import functools
import io
import json
import re
import tokenize
from collections.abc import Iterator
from pathlib import Path

import pytest

from db.locations import extra_locations

from .conftest import VETTED, fresh_database, run_migrate

PYTHON = Path(__file__).resolve().parents[2] / "python"
KEY = re.compile(r"^(/services/|/migrations/|state:)")
# Salesforce REST paths that look like keys (a vendor API's URL path, not a key-value key). They are recognised by what they say, not by
# the file that holds them: the connector's code moves between folders (it was split between app/connectors/sources/ and app/ee/), and
# a path list of files would then report the new location's URLs as keys. A root that real keys also live under (/services/auth/, which
# Salesforce's Headless Identity API shares) cannot be listed here: those strings are classified in NOT_READ instead, and
# test_no_real_key_is_taken_for_a_rest_path fails if a real key ever falls under a listed root.
REST_PATHS = re.compile(r"^/services/(data|oauth2|Soap|apexrest|async)(/|$)")

# the role each service connects as (process_monitor.sh: its own login when set; the configuration-only services use the kv login)
SERVICES = {
    "connectors": ["app.connectors_main"],
    "query": ["app.query_main"],
    "indexing": ["app.indexing_main"],
    "kv": ["app.embedding_main", "app.docling_main", "app.parsing_main", "app.extraction_main"],
}

# connectors and query: everything but these
NODE_ONLY = ("/services/smtp", "/services/slackBot", "/services/auth/", "/services/mcp/accessPolicy/", "crawl:")

# The grants: key (exact), "prefix*", or "re:<regex>" -> the function that reads it at run time ("path::Qualified.name" below
# backend/python, never a line number, so an edit elsewhere in the file moves nothing) and the read, as text one line in it holds:
# the key or the constant that names it. A constant's definition is not a read; a store built at module level around the key is
# cited by that binding. Reads only; writes are the revision's own allow-lists.
_META = "re:^/services/connectors/[^/]+/metadataSchemas/"
_OWN_LEASE = "re:^/services/keyFence/live/[^/]+/indexing-"  # its own lease only (key_fence.lease_key: <fp8>/<service>-<host>-<pid>)
_PROBE = {_META: "/services/connectors/c1/metadataSchemas/latest", _OWN_LEASE: "/services/keyFence/live/5f5342e2/indexing-h-1"}
READS = {
    "kv": {
        "/services/aiModels": ("app/embedding_main.py::_local_model_in_use", "config_node_constants.AI_MODELS.value"),         # also utils/llm.py::is_local_cpu_embedding_configured (docling, parsing), extraction/client.py::ExtractionClient._context_length_ceiling
        # the AI mode resolver lowers a Private mode to what the probed local endpoints serve (ai_mode/resolver.py, StoredCapsReader)
        "/services/aiEndpointCaps": ("app/ai_mode/caps.py::CapsStore.all", "get_config(ENDPOINT_CAPS_KEY"),
        "/services/secretKeys": ("app/api/middlewares/auth.py::isJwtTokenValid", "config_node_constants.SECRET_KEYS.value"),  # parsing and extraction routes; policy_store.py::IdentityPolicyStore.pseudonym_key (pseudonyms)
        "/services/aiGateway/identityPolicy": ("app/services/model_identity/policy_store.py::IdentityPolicyStore._load", "config_node_constants.AI_GATEWAY_IDENTITY_POLICY.value"),  # routes/parsing.py::_parse_file, routes/extraction.py::classify
        "/services/metricsCollection": ("app/plugins/telemetry_push/pusher.py::MetricsPusher._load_config", "get_config(METRICS_CONFIG_KEY"),  # embedding, docling (the push plug-in binds the pusher at start; loaded from app/plugins_manifest.py, not imported)
        "/migrations/etcd_to_redis": ("app/config/configuration_service.py::ConfigurationService._start_watch.watch_worker", "_migration_completed(migration_flag_key)"),  # every ConfigurationService
        # parsing and extraction bind the fleet breaker at start (fleet_redis.bind_service_fleet): created if absent, then read
        "/services/indexing/spendGuard/hmacKey": ("app/services/llm_gateway/fleet_breaker.py::load_install_secret", "get_config(INSTALL_HMAC_KEY_PATH"),
        "/services/redis": ("app/config/configuration_service.py::ConfigurationService.get_redis_config", "config_node_constants.REDIS.value"),  # the same: fleet_redis.py::fleet_redis_config
        # the fleet breaker's key is an encrypted write, and every encrypted write compares the fence (encrypted_store.py)
        "/services/keyFence": ("app/config/key_fence.py::KeyFence.check", "FENCE_KEY"),
    },
    "indexing": {
        "state:*": ("app/services/pg_state.py::PgState.lock_owner", "fetchval(_GET, LOCK_PREFIX"),
        "/services/scopeFields/*": ("app/services/permissions/generation.py::init_scope_generation", "get_config(ENABLED_KEY"),
        "/services/vectordb/*": ("app/services/vector_db/strategy_resolver.py::resolve_persisted_strategy_name", "get_config(STRATEGY_CONFIG_KEY"),
        "/services/platform/artifactRollout/membership/*": ("app/services/messaging/membership.py::read_entries_from_config", "list_keys_in_directory(MEMBERSHIP_DIRECTORY)"),
        "/services/entityCleanup/*": ("app/connectors/services/entity_cleanup_intents.py::_STORE", "ConnectorIntentStore(PENDING_DIRECTORY"),  # entity_index_rebuild.py::EntityIndexRebuilder._reconcile_entity_cleanup
        "/migrations/class_units_backfill/*": ("app/modules/indexing/class_units_backfill.py::_backfill_pass", "get_config(flag_key"),
        # the PDF page limit audit (indexing_main.py::run_pdf_page_limit_audit_once): its done flag, cursor and rerun count (platform_0013)
        "/migrations/pdf_page_limit_audit*": ("app/modules/indexing/pdf_page_limit_audit.py::run_pdf_page_limit_audit", "get_config(FLAG_KEY"),
        # the vector storage autotuner's rebuild claim (indexing_main.py builds SharedRebuildGate), read and written (platform_0016)
        "/services/vectorStorage/autotune/rebuildClaim": (
            "app/services/vector_db/layout_autotune/rebuild_gate.py::SharedRebuildGate.seconds_since_last_rebuild",
            "get_config(REBUILD_CLAIM_KEY",
        ),
        "/services/secretKeys": ("app/core/envelope.py::configure_from_config.load", "config_node_constants.SECRET_KEYS.value"),
        "/services/endpoints": ("app/modules/transformers/blob_storage.py::BlobStorage._get_auth_and_config", "config_node_constants.ENDPOINTS.value"),
        "/services/storage": ("app/modules/transformers/blob_storage.py::BlobStorage.storage_type", "config_node_constants.STORAGE.value"),
        "/services/arangodb": ("app/health/health.py::Health.health_check_arango", "config_node_constants.ARANGODB.value"),
        "/services/kafka": ("app/services/messaging/utils.py::MessagingUtils._create_kafka_consumer_config", "config_node_constants.KAFKA.value"),
        "/services/redis": ("app/config/configuration_service.py::ConfigurationService.get_redis_config", "config_node_constants.REDIS.value"),
        "/services/qdrant": ("app/services/vector_db/qdrant/qdrant.py::QdrantService.connect", "config_node_constants.QDRANT.value"),
        "/services/pgvector": ("app/services/vector_db/pgvector/pgvector.py::PgVectorService._load_config", "config_node_constants.PGVECTOR.value"),
        "/services/opensearch": ("app/services/vector_db/opensearch/opensearch.py::OpenSearchService.connect", "config_node_constants.OPENSEARCH.value"),
        "/services/redis-vector": ("app/services/vector_db/redis/redis_vector.py::RedisVectorService._load_config", "config_node_constants.REDIS_VECTOR.value"),
        "/services/aiModels": ("app/modules/transformers/entity_vectorstore.py::EntityVectorStore._load_embedding_configs", "config_node_constants.AI_MODELS.value"),
        # the AI mode resolver lowers a Private mode to what the probed local endpoints serve (ai_mode/resolver.py, StoredCapsReader)
        "/services/aiEndpointCaps": ("app/ai_mode/caps.py::CapsStore.all", "get_config(ENDPOINT_CAPS_KEY"),
        "/services/aiGateway/identityPolicy": ("app/services/model_identity/policy_store.py::IdentityPolicyStore._load", "config_node_constants.AI_GATEWAY_IDENTITY_POLICY.value"),
        "/services/namedEntities": ("app/modules/named_entities/domain/config.py::load_named_entity_config", "config_node_constants.NAMED_ENTITIES.value"),
        "/services/metricsCollection": ("app/plugins/telemetry_push/pusher.py::MetricsPusher._load_config", "get_config(METRICS_CONFIG_KEY"),
        "/services/platform/settings": ("app/services/featureflag/platform_settings.py::read_platform_feature_flags", "PLATFORM_SETTINGS_KEY"),  # pipeline stages
        "/services/file_types/config": ("app/services/messaging/kafka/handlers/record.py::RecordEventHandler._disabled_file_types", "get_config(file_types.FILE_TYPES_CONFIG_KEY"),  # the record event handler
        "/migrations/kh_listing_state_v1": ("app/services/graph_db/neo4j/neo4j_provider.py::Neo4jProvider._kh_listing_state_ready", "get_config(KH_LISTING_STATE_FLAG"),
        "/migrations/etcd_to_redis": ("app/config/configuration_service.py::ConfigurationService._start_watch.watch_worker", "_migration_completed(migration_flag_key)"),
        _META: ("app/modules/record_metadata/schemas.py::MetadataSchemaRegistry._read", "self._get(schema_key("),  # sink_orchestrator.py::SinkOrchestrator._project_properties (indexing)
        "/services/indexing/spendGuard": ("app/modules/pipeline/pause_judge.py::spend_limits_source.read", "get_config(SPEND_GUARD_KEY"),  # the pause judge (pipeline/runtime.py::build_pipeline_runtime)
        "/services/indexing/spendGuard/hmacKey": ("app/services/llm_gateway/fleet_breaker.py::load_install_secret", "get_config(INSTALL_HMAC_KEY_PATH"),  # indexing_main.py::_bind_fleet_state, at start
        # the class admission's live numbers: indexing_main.py::lifespan attaches the store (attach_parse_admission_config)
        "/services/indexing/parseAdmission": ("app/modules/parse_engine/admission.py::LiveAdmissionConfig.refresh", "ADMISSION_CONFIG_KEY"),
        # the record index backfill (app/scripts/record_index_backfill.py, run in indexing's environment): the catalog, read through
        # GenerationalCatalogStore (the v1 pages of a scope it has not saved, and the v1 seal it lists), and its checkpoints
        "/services/recordIndex/catalog/*": ("app/modules/attributes/catalog_store.py::GenerationalCatalogStore._load_v1_scope", "self._v1_dir(org_id, scope)"),
        "/services/recordIndex/backfill/*": ("app/modules/record_index/stores.py::ConfigCheckpointStore.load", "self._key(org_id, connector_id)"),
        # the key fence: compared on every encrypted write (encrypted_store.py); its own lease kept at start (boot_keys.py), an upsert
        "/services/keyFence": ("app/config/key_fence.py::KeyFence.check", "FENCE_KEY"),
        _OWN_LEASE: ("app/config/key_fence.py::write_lease", "lease_key(fp, instance)"),
        # the record index projector (indexing_main.py runs it): the catalog it projects with, the coverage it marks, its own state (platform_0030)
        "/services/attributeCatalog/*": ("app/modules/attributes/catalog_store.py::GenerationalCatalogStore._pointer", "self._scope_dir(org_id, scope) + _POINTER"),
        "/services/attributeCoverage/*": ("app/modules/attributes/coverage.py::CoverageStore.load", "_key(org_id, connector_id)"),
        "/services/recordIndex/projector/*": ("app/modules/record_index/projector_state.py::ConfigProjectorState._get", "get_config(key"),
        # points repair (indexing_main.py runs it per org): its cursor, read and written (platform_0018), and whether the org's erase was asked for
        "/services/indexing/pointsRepair/*": ("app/modules/indexing/points_repair.py::repair_completed_without_points", "get_config(state_key(org_id)"),
        "/services/janitor/orgPurge/requested/*": ("app/services/principal_lifecycle/purge_results.py::org_purge_requested", "get_config(org_requested_key(org_id)"),
        # a deleteRecord the consumer gave up on records its conversation redaction intent there (platform_0023): the write is an
        # upsert, which row security checks against the read policy too; the reads are the intent module's own
        "/services/janitor/conversationRecordRedaction/pending/*": ("app/connectors/services/conversation_redaction_intents.py::due_entries", "DIRECTORY"),
        # the memory projector's watermarks (platform_0026): indexing hosts the projector, which reads and writes them
        "/services/memory_index/watermark/*": ("app/modules/memory_index/watermarks.py::ProjectionWatermarks._read", "get_config(key, use_cache=False"),
    },
}

# Every key query may write, in the notation of READS. Each revision that changes the matrix replaces the whole function, so one built
# on an older definition would drop a grant without a conflict: a new grant is added here too, and none leaves unnoticed.
_MCP = "re:^/services/mcp/(?!accessPolicy/)"
_QUERY_LEASE = "re:^/services/keyFence/live/[^/]+/query-"
_PROBE |= {_MCP: "/services/mcp/credentials/i1/u1", _QUERY_LEASE: "/services/keyFence/live/5f5342e2/query-h-1"}
QUERY_WRITES = (
    "/services/toolset-instances", "/services/toolsets/*", "/services/oauths/toolsets/*", "/services/toolset-user-instances/*",
    "/services/toolset-personal-owners/*", "/services/toolset-tool-rules/*", "/services/api-toolsets/*", _MCP,
    "/services/agents/*", "/services/aiModelApiModes", "/services/scopeFields/*", "/services/vectordb/*", "state:*",
    "/services/sandbox/alerts/*", "/services/aiEndpointCaps", "/services/agentHarness/credentials/*",
    "/services/agentHarness/credentialKeys", "/services/controlPlane/credentials/*", _QUERY_LEASE,
    "/services/janitor/chatCancelledUploads/uploads/*", "/services/memory_index/watermark/*",
)

_CONN = "connector configuration, credentials and leases: the connectors service and query's agent tools"
_TOOLS = "toolsets, API toolsets, MCP servers and their credentials: query's agents and the connectors service's admin routes"
_ADMIN = "the Node API's own settings"
_QUERY = "query only (chat, agents, search)"
_CJOBS = "the connectors service's own background jobs and migrations (containers/connector.py, connectors_main.py)"
_ENVFB = "named by ConfigurationService's environment fallback (a key comparison), read only by the service that opens that store"
_DEAD = "named in config_node_constants, read by no code"
_LIST = "listed in encrypted_store.py as stored unencrypted, not read there"
# Reachable from a service's entry module but never read by it at run time, with why.
_COMMON_NOT_READ = {
    "/services/connectors/*": _CONN, "/services/oauth/*": _CONN,
    "/services/oauths/*": _TOOLS, "/services/toolset*": _TOOLS,
    "/services/api-toolsets*": _TOOLS, "/services/mcp*": _TOOLS, "/services/agents/*": _QUERY, "/services/webSearch": _QUERY,
    "/services/agent-tool-confirmations*": "admin confirmations of service account agents' tools (agent_tool_confirmation.py): query's "
                                          "agents and the connectors service's routes",
    "/services/aiModelApiModes": "read only by query, which creates the store at start (query_main.py::initialize_container); elsewhere get_llm_api_mode_store() is None",
    "/services/codingSessions*": "each person's sessions collection and folder ids: the connectors service's upload route",
    "/services/systemPrompts": _QUERY, "/services/demoData/*": "demo data markers: the connectors service and query's retrieval",
    "/services/softDeletePurge/*": _CJOBS, "/services/storageRelease/*": _CJOBS, "/services/lateWriteSweep/*": _CJOBS,
    "/services/storageMigration/*": _CJOBS, "/migrations/*": _CJOBS, "/services/janitor/*": _CJOBS,
    "re:^/services/auth/headless/": "Salesforce Headless Identity REST paths (sources/external/salesforce/salesforce_data_source.py), not keys; "
                                    "/services/auth/ is also the Node API's own settings, so the root cannot go in REST_PATHS",
    "/services/deployment": "read by the connectors container at start (containers/connector.py::initialize_container); " + _LIST,
    "/services/migrations": _DEAD, "/services/inheritance": _DEAD, "/services/neo4j": _DEAD, "/services/message-broker": _DEAD,
    "/services/redis-streams": _DEAD, "/services/aiModels/*": _DEAD + " (/services/aiModels/embedding)",
    # the agent harness and the control plane: reachable through shared modules (configuration_service.py names the sandbox-plane
    # component documents; the agent loop and the credential service name the rest), read by none of these services
    "/services/agentHarness/components/*": "sandbox-plane component documents: read only by a process started with a component identity "
                                           "(egress proxy, sandbox broker; utils/encryption/component_key.py)",
    "/services/agentHarness/*": "the agent harness's settings, credential vault and role credentials: the Node API, query's agents, "
                                "the connectors service's token refresh and the harness worker and gateways",
    "/services/controlPlane/*": "control-plane bindings and their credentials: the Node API, query's agents and the connectors service",
    "/services/sandbox/alerts*": "the code sandbox load alerts' cooldown claims (sandbox_alerts/cooldown.py::AlertCooldown.key): query only, "
                                 "which starts the alert loop (query_main.py::lifespan) and writes them (platform_0011)",
    "/services/licence/*": "the licence answer for copying permissions (permission_sync_gate.py): read only in the connectors service, by "
                           "the sync processor its factory initializes (connector_factory.py), the connector registry and the licence "
                           "watch (licence_lift.py::watch_licence)",
    "/services/customSource/schemaLocks/*": "the lock around a change of a custom source's fields (custom_source/attributes.py): taken and released only "
                                            "in the connectors service, by its push routes and the removal of a source or an organisation",
    "/services/extentAb/*": "an evaluation run's arm per person and chat run id (chat_modes/extent.py::read_arm): read only by query's Private chat "
                            "turns, and only with PIPESHUB_PRIVATE_EXTENT_AB=1; reachable here through shared chat-mode modules",
    "/services/mongodb": _ADMIN, "/services/smtp": _ADMIN, "/services/slackBot": _ADMIN, "/services/auth/*": _ADMIN, "crawl:*": _ADMIN,
}
NOT_READ = {
    "indexing": {**_COMMON_NOT_READ,
                 "/services/keyFence/live/*": "other processes' leases: read by the recover command (the Node API's login); "
                                              "indexing writes its own (READS)",
                 "/services/platform/*": "only settings (READS) and the rollout membership (READS) under it are read",
                 "/services/scopeFields*": "the keys under /services/scopeFields/ are in READS",
                 "/services/recordIndex/catalog": "the root of the catalog's keys: the keys under it are in READS",
                 "/services/recordIndex/backfill": "the root of the backfill checkpoints: the keys under it are in READS"},
    "kv": {**_COMMON_NOT_READ,
           "/services/attributeCatalog/*": "the attribute catalog v2: written by the connectors service, read by query and indexing",
           "/services/attributeCoverage/*": "attribute coverage: written by the connectors service's syncs and indexing's projector",
           "state:*": "runtime locks, leases and retry counters: the message consumers (connectors, indexing, query)",
           "/services/recordIndex/*": "the record index's attribute catalog and backfill checkpoints: the connectors service, query and indexing",
           "/services/scopeFields*": "register_scope_generation runs in connectors_main, indexing_main and query_main only",
           "/services/vectordb/*": "vector collection settings: indexing and query",
           "/services/platform/*": "feature flags and rollout membership: read by the indexing pipeline, query and the connectors service",
           "/services/entityCleanup/*": "cleanup intents: the connectors service and indexing",
           "/services/memory_index/*": "the memory projector's watermarks (platform_0026): indexing reads and writes them, the connectors "
                                       "service's org purge erases them and query's embedding model change resets them "
                                       "(platform_0032); reachable here through the org purge (org_purge.py)",
           "/services/indexing/pointsRepair/*": "points repair state: indexing (indexing_main.py runs the repair) and the org purge in the connectors service",
           "/services/endpoints": "service URLs: read by query, indexing and the connectors service (caller_role.py is not mounted here)",
           "/services/storage": "storage settings: the Node API and indexing's blob reads",
           "/services/namedEntities": "named-entity settings: indexing and query",
           "/services/arangodb": "BaseAppContainer's ArangoDB client is resolved only by services with a graph connection; " + _ENVFB,
           "/services/kafka": _ENVFB, "/services/qdrant": _ENVFB, "/services/opensearch": _ENVFB,
           "/services/redis-vector": _ENVFB, "/services/pgvector": "the pgvector store: indexing and query",
           "/services/file_types/config": "file-type settings: read by indexing's record event handler only (record.py::RecordEventHandler._disabled_file_types)",
           "/services/keyFence/live/*": "leases: kept by the services boot_keys.boot_guard starts (connectors, query, indexing mains); "
                                        "the kv services compare the fence (READS) and keep none",
           "/services/indexing/spendGuard": "the pause caps of stage jobs: read by the indexing pipeline's pause judge only (modules/pipeline/runtime.py::build_pipeline_runtime)",
           "/services/indexing/parseAdmission": "the class admission's numbers: only indexing_main.py::lifespan attaches the store; elsewhere "
                                                "the wiring's LiveAdmissionConfig(None) reads no key (parse_engine/wiring.py::_Registry)"},
}


# The function the policies on platform.kv_entries judge a key with. A build whose migrations add their own policies names its
# function, and the entries for the keys its own code reaches, in a kv_access.json beside them ("READS", "NOT_READ": an entry
# replaces the same key's entry in the other map; "QUERY_WRITES" adds the keys query may write there, "PROBES" a
# key for each "re:" entry).
MATRIX = "platform.kv_may"
for _path in (Path(location) / "kv_access.json" for location in extra_locations()):
    if not _path.is_file():
        continue
    _overlay = json.loads(_path.read_text(encoding="utf-8"))
    for _mine, _other in (("READS", NOT_READ), ("NOT_READ", READS)):
        for _role, _entries in _overlay.get(_mine, {}).items():
            for _key in _entries:
                _other[_role].pop(_key, None)
            (READS if _mine == "READS" else NOT_READ)[_role].update(
                {k: tuple(v) if isinstance(v, list) else v for k, v in _entries.items()})
    MATRIX = _overlay.get("MATRIX", MATRIX)
    QUERY_WRITES = (*QUERY_WRITES, *_overlay.get("QUERY_WRITES", ()))
    _PROBE.update(_overlay.get("PROBES", {}))


def _scope(node: ast.AST) -> Iterator[tuple[str, ast.AST]]:
    """(name, node) for each def, class and assigned name in node's own scope, inside if/try/with blocks too."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield child.name, child
        elif isinstance(child, (ast.Assign, ast.AnnAssign)):
            for target in child.targets if isinstance(child, ast.Assign) else [child.target]:
                if isinstance(target, ast.Name):
                    yield target.id, child
        else:
            yield from _scope(child)


# The same as backend/python/tests/permissions/matrix.py, which this package cannot import (test_cited_line_is_the_matrix_one).
def cited_line(path: Path, where: str, snippet: str) -> int | None:
    """The line holding `snippet` in the code of the def, class or assignment the dotted name `where` names in `path`, or
    None when the name is gone, bound twice in its scope (a later binding replaces the cited one) or no longer holds it.
    A class's decorators count; comments, bare strings (docstrings) and the defs and classes nested inside do not (a
    nested function is cited by its own dotted name)."""
    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")  # not splitlines(): ast counts only newlines, not \f or U+2028
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.COMMENT:  # blanked in place, so lines and columns still match the ast
            (row, col), (_, end) = tok.start, tok.end
            lines[row - 1] = lines[row - 1][:col] + " " * (end - col) + lines[row - 1][end:]
    nodes = [ast.parse(text)]
    for part in where.split("."):
        nodes = [n for parent in nodes for name, n in _scope(parent) if name == part]
        if len(nodes) != 1:
            return None

    def span(n: ast.AST) -> range:
        return range(min([n.lineno] + [d.lineno for d in getattr(n, "decorator_list", [])]), n.end_lineno + 1)

    n = nodes[0]
    if isinstance(n, (ast.Assign, ast.AnnAssign)):
        segment = ast.get_source_segment("\n".join(lines), n) or ""  # by column: `A = None; B = "key"` is two statements
        return n.lineno + segment[:segment.index(snippet)].count("\n") if snippet in segment else None
    skip = {i for c in ast.walk(n) if c is not n and (isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            or isinstance(c, ast.Expr) and isinstance(c.value, ast.Constant) and isinstance(c.value.value, str))
            for i in span(c)}
    return next((i for i in span(n) if i not in skip and snippet in lines[i - 1]), None)


def _module_file(mod: str, root: Path | None = None) -> Path | None:
    p = (root or PYTHON) / mod.replace(".", "/")
    return p.with_suffix(".py") if p.with_suffix(".py").exists() else (p / "__init__.py" if (p / "__init__.py").exists() else None)


def _closure(entry: str, root: Path | None = None) -> dict[str, ast.Module]:
    seen: dict[str, ast.Module] = {}
    todo = [entry]
    while todo:
        mod = todo.pop()
        f = _module_file(mod, root)
        if mod in seen or f is None:
            continue
        tree = seen[mod] = ast.parse(f.read_text(encoding="utf-8"))
        parts = mod.split(".")
        todo += [".".join(parts[:i]) for i in range(1, len(parts))]                    # a package's __init__ runs first
        pkg = mod if f.name == "__init__.py" else mod.rsplit(".", 1)[0]
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                todo += [a.name for a in n.names if a.name.startswith("app")]
            elif isinstance(n, ast.ImportFrom):
                base = n.module or ""
                if n.level:
                    base = ".".join(pkg.split(".")[: len(pkg.split(".")) - (n.level - 1)] + ([base] if base else []))
                if base.startswith("app"):
                    todo += [base, *(f"{base}.{a.name}" for a in n.names)]
    return seen


def _constants(root: Path | None = None) -> dict[str, str]:
    tree = ast.parse(((root or PYTHON) / "app/config/constants/service.py").read_text(encoding="utf-8"))
    cls = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "config_node_constants")
    return {s.targets[0].id: s.value.value for s in cls.body if isinstance(s, ast.Assign) and isinstance(s.value, ast.Constant)}


def is_key(text: str) -> bool:
    return KEY.match(text) is not None and REST_PATHS.match(text) is None


@functools.cache
def reachable_keys(entry: str, root: Path | None = None) -> dict[str, str]:
    """{key as written (placeholders as x): the first module that names it}; ``root`` is the python folder (the tests' own tree)"""
    consts, out = _constants(root), {}
    for mod, tree in sorted(_closure(entry, root).items()):
        for n in ast.walk(tree):
            key = None
            if (isinstance(n, ast.Attribute) and n.attr == "value" and isinstance(n.value, ast.Attribute)
                    and isinstance(n.value.value, ast.Name) and n.value.value.id == "config_node_constants"):
                key = consts[n.value.attr]
            elif isinstance(n, ast.Constant) and isinstance(n.value, str) and is_key(n.value):
                key = n.value
            elif isinstance(n, ast.JoinedStr):
                s = "".join(v.value if isinstance(v, ast.Constant) else "x" for v in n.values)
                key = s if is_key(s) else None
            if key is not None:
                out.setdefault(key, mod)
    return out


def _entry_matches(entry: str, key: str) -> bool:
    if entry.startswith("re:"):
        return re.match(entry[3:], key) is not None
    return key.startswith(entry[:-1]) if entry.endswith("*") else key == entry


def _reachable(role: str) -> dict[str, str]:
    keys: dict[str, str] = {}
    for entry in SERVICES[role]:
        for k, mod in reachable_keys(entry).items():
            keys.setdefault(k, f"{entry}: {mod}")
    return keys


def test_the_scan_finds_the_keys_it_must():
    """The scan itself: it sees constants, literals, f-strings and lazily imported modules."""
    keys = reachable_keys("app.extraction_main")
    for k in ("/services/aiGateway/identityPolicy", "/services/secretKeys", "/services/aiModels", "/services/connectors/x/config",
              "state:lease:", "/migrations/etcd_to_redis"):
        assert k in keys, k
    assert not any(k.startswith("/services/data/") for k in keys)          # Salesforce REST paths are not keys


def test_a_url_path_is_not_a_key(tmp_path):
    """A vendor REST path next to a config read is not a key, wherever the module sits; a key beside it, or a near miss, still is."""
    mod = tmp_path / "app" / "ee" / "anywhere"
    mod.mkdir(parents=True)
    (tmp_path / "app" / "config" / "constants").mkdir(parents=True)
    (tmp_path / "app" / "config" / "constants" / "service.py").write_text("class config_node_constants:\n    X = '/services/x'\n")
    (mod / "reader.py").write_text(
        'async def f(api_version, cfg):\n'
        '    urls = (f"/services/data/v{api_version}/query/", "/services/oauth2/revoke", "/services/data", "/services/Soap/u/x",\n'
        '            "/services/apexrest/x", f"/services/async/{api_version}")\n'
        '    near = ("/services/dataRetention", "/services/datax", "/services/oauth/x", "/services/oauths/x", "/services/soap/x",\n'
        '            "/services/asyncJobs")\n'
        '    return urls, near, await cfg.get_config("/services/real/key")\n')
    assert set(reachable_keys.__wrapped__("app.ee.anywhere.reader", tmp_path)) == {
        "/services/real/key", "/services/dataRetention", "/services/datax", "/services/oauth/x", "/services/oauths/x", "/services/soap/x",
        "/services/asyncJobs"}


def test_no_real_key_is_taken_for_a_rest_path():
    """The keys the code really uses (the Python constants and the Node API's paths) are never under a root REST_PATHS drops."""
    node = (PYTHON.parent / "nodejs/apps/src/modules/configuration_manager/paths/paths.ts").read_text(encoding="utf-8")
    real = {*_constants().values(), *re.findall(r"'(/services/[^']*|/migrations/[^']*)'", node)}
    assert len(real) > 20, real                                            # the scan of paths.ts found its keys
    assert [k for k in sorted(real) if KEY.match(k) and not is_key(k)] == []


@pytest.mark.parametrize("role", sorted(READS))
def test_each_reader_citation_names_its_key(role):
    wrong = [(key, where, text) for key, (where, text) in READS[role].items()
             if cited_line(PYTHON / where.partition("::")[0], where.partition("::")[2], text) is None]
    assert wrong == []


_READER = """\
FLAG = "/migrations/x"


class Store:
    async def load(self):
        return await self.config.get_config(config_node_constants.AI_MODELS.value)

    async def other(self):
        return None
"""
_MOVED = _READER.replace("return await self.config.get_config(config_node_constants.AI_MODELS.value)", "return None", 1).replace(
    "    async def other(self):\n        return None", "    async def other(self):\n        return await self.config.get_config(config_node_constants.AI_MODELS.value)")


@pytest.mark.parametrize(("source", "line"), [
    (_READER, 6),
    ("import os\n\n\n" + _READER, 9),                                    # an unrelated edit shifts every line
    (_READER.replace("config_node_constants.AI_MODELS.value", "None"), None),
    (_READER.replace("def load", "def load_all"), None),
    (_MOVED, None),
    (_READER.replace("        return await", "        async def helper():\n            return await"), None),
    (_READER.replace("        return await", "        # return await").replace("AI_MODELS.value)\n", "AI_MODELS.value)\n        return None\n"), None),
], ids=["intact", "lines-shifted", "code-deleted", "function-renamed", "moved-to-another-function", "moved-into-a-nested-function",
        "commented-out"])
def test_a_citation_holds_only_while_its_function_names_the_key(tmp_path, source, line):
    path = tmp_path / "store.py"
    path.write_text(source)
    assert cited_line(path, "Store.load", "config_node_constants.AI_MODELS.value") == line
    assert cited_line(path, "FLAG", "/migrations/x") == source.splitlines().index('FLAG = "/migrations/x"') + 1


def test_a_constant_citation_is_only_its_own_statement(tmp_path):
    path = tmp_path / "keys.py"
    path.write_text('FLAG = None; OTHER = "/migrations/x"\n')
    assert cited_line(path, "OTHER", "/migrations/x") == 1
    assert cited_line(path, "FLAG", "/migrations/x") is None
    path.write_text('OTHER = (\n    # "/migrations/x"\n    None\n)\n')                   # a comment inside the statement
    assert cited_line(path, "OTHER", "/migrations/x") is None
    path.write_text('FLAG = "/migrations/x"\nFLAG = None\n')                         # the later binding is the one in use
    assert cited_line(path, "FLAG", "/migrations/x") is None


def test_cited_line_is_the_matrix_one():
    def source(path: Path) -> dict[str, str]:
        text = path.read_text(encoding="utf-8")
        return {n.name: ast.get_source_segment(text, n) for n in ast.parse(text).body
                if isinstance(n, ast.FunctionDef) and n.name in ("_scope", "cited_line")}
    assert source(Path(__file__)) == source(PYTHON / "tests/permissions/matrix.py")


@pytest.mark.parametrize("role", sorted(READS))
def test_every_reachable_key_is_classified_as_read_or_not_read(role):
    """Under-grant, by review: a key a service can reach and its role cannot read needs a reason it is never read."""
    loose = [(k, where) for k, where in sorted(_reachable(role).items())
             if not any(_entry_matches(e, k) or _entry_matches(e, k.rstrip("/") + "/x") for e in (*READS[role], *NOT_READ[role]))]
    assert loose == [], f"pipeshub_{role}: classify these keys in READS (with the line that reads them) or NOT_READ (with why): {loose}"


@pytest.fixture(scope="module")
def matrix(cluster):
    """A database at the heads; yields may(role, key): may that role read the key in enforce."""
    name = "t_kv_access_map"
    fresh_database(cluster, name, VETTED)
    assert run_migrate(cluster.url(name, "pipeshub_migrate")).returncode == 0
    with cluster.admin(name) as a:
        def may(role: str, key: str, write: bool = False) -> bool:
            a.execute(f"SET ROLE pipeshub_{role}")
            try:
                return a.execute(f"SELECT {MATRIX}(%s, %s)", (key, write)).fetchone()[0]
            finally:
                a.execute("RESET ROLE")
        # Of kv_may and of the matrix an overlay puts around it: either may name a key of its own.
        may.source = "\n".join(
            a.execute("SELECT prosrc FROM pg_proc WHERE oid = %s::regprocedure", (f"{f}(text,boolean)",)).fetchone()[0]
            for f in dict.fromkeys(("platform.kv_may", MATRIX)))
        yield may
    with cluster.admin() as a:
        a.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _probe(entry: str) -> str:
    """A key the entry covers; a "re:" entry has its own even when the pattern ends in "*"."""
    return _PROBE.get(entry) or (entry[:-1] + "x" if entry.endswith("*") and not entry.startswith("re:") else entry)


@pytest.mark.postgres
@pytest.mark.parametrize("role", sorted(READS))
def test_the_role_can_read_every_key_it_reads(matrix, role):
    """Under-grant, against the matrix: every READS entry is readable in enforce (a prefix through a key under it)."""
    probe = {e: _probe(e) for e in READS[role]}
    assert [e for e, k in probe.items() if not matrix(role, k)] == []


@pytest.mark.postgres
@pytest.mark.parametrize("role", sorted(READS))
def test_the_role_can_read_nothing_else(matrix, role):
    """Over-grant: on every key the code names, the keys under it and made-up ones, the matrix grants exactly what READS lists."""
    universe = {"/services/someNewProvider", "/services/someNewProvider/secret", "/migrations/some_new_flag", "state:x", "other:x"}
    for k in _reachable(role):
        universe |= {k, k.rstrip("/") + "/x"}
    for e in (*READS[role], *NOT_READ[role]):
        if not e.startswith("re:"):
            universe |= {e.rstrip("*"), e.rstrip("*") + "x"}
    wrong = [(k, got) for k in sorted(universe)
             if (got := matrix(role, k)) != any(_entry_matches(e, k) for e in READS[role])]
    assert wrong == [], f"pipeshub_{role}: the matrix and READS disagree on (key, matrix grants): {wrong}"


@pytest.mark.postgres
@pytest.mark.parametrize("role", ["connectors", "query"])
def test_connectors_and_query_read_every_reachable_key_but_the_node_api_own(matrix, role):
    refused = [(probe, where) for key, where in sorted(_reachable(role).items()) for probe in sorted({key, key.rstrip("/") + "/x"})
               if not matrix(role, probe) and not probe.startswith(NODE_ONLY)]
    assert refused == []
    assert [p for p in NODE_ONLY if matrix(role, p + "x" if p.endswith((":", "/")) else p)] == []


@pytest.mark.postgres
def test_the_symbol_unit_kind_backfill_can_read_and_write_its_marker_and_position_in_enforce(matrix):
    """The back-fill (indexing) reads and writes its marker and its resume position; the readers of the marker (query: chat and search)
    read it. Without the grant the back-fill could not read its position, and would start from the first org on every pass."""
    source = (PYTHON / "app/services/vector_db/symbol_unit_kind.py").read_text(encoding="utf-8")
    prefix = re.search(r'^MARKER_KEY = f"(/services/[^/{]+/)', source, re.M).group(1)      # the namespace the code writes under
    marker = prefix + "records/symbolUnitKindBackfilled"
    position = marker + "/position"
    for key in (marker, position):
        assert matrix("indexing", key) and matrix("indexing", key, write=True), key
        assert matrix("query", key), key
        assert not matrix("kv", key), key           # the configuration-only services never read it


def _named_keys(source: str) -> set[str]:
    """A key for every key, prefix and pattern the matrix's SQL names, for any role."""
    # A key put together from pieces would be read here as its pieces, so its grant would go unchecked: write it as one literal.
    assert not re.search(r"\|\||\bconcat(_ws)?\s*\(|\bformat\s*\(", source, re.I), "the matrix builds a key from pieces"
    # "([0-9a-f]{24})?" is an org's id that may stand before the key: a key without it and one with it.
    named = {k.removeprefix("^").removesuffix("$").replace("([0-9a-f]{24})?", org).replace("[^/]+", "x")
             for k in re.findall(r"'([^']+)'", source) if not k.startswith("pipeshub_") for org in ("", "0" * 24)}
    # A pattern left in a name is no key, so its grant would go unchecked: teach this function the pattern.
    assert [k for k in named if re.search(r"[\\\[\](){}*+?$|^]", k)] == []
    return named


def test_a_key_the_matrix_builds_from_pieces_or_leaves_as_a_pattern_is_refused():
    assert _named_keys("p_key ^@ '/services/a/' OR p_key ~ '^/services/b/[^/]+'") == {"/services/a/", "/services/b/x"}
    assert _named_keys("p_key ~ '^([0-9a-f]{24})?/services/c$'") == {"/services/c", "0" * 24 + "/services/c"}
    for source in ("p_key ^@ ('/services/a/' || 'b/')", "p_key ^@ concat('/services/a/', 'b/')", "p_key ~ '^/services/(a|b)/'"):
        with pytest.raises(AssertionError):
            _named_keys(source)


def test_a_pattern_that_ends_in_a_star_is_probed_with_its_own_key(monkeypatch):
    monkeypatch.setitem(_PROBE, "re:^/services/custom/.*", "/services/custom/x")
    assert [_probe(e) for e in ("re:^/services/custom/.*", "/services/a/*", "/services/b")] == ["/services/custom/x", "/services/a/x", "/services/b"]


@pytest.mark.postgres
def test_query_writes_exactly_the_listed_keys(matrix):
    probe = {e: _probe(e) for e in QUERY_WRITES}
    assert [e for e, k in probe.items() if not matrix("query", k, write=True)] == [], "grants the matrix lost"
    named = _named_keys(matrix.source) | set(_reachable("query")) | {_probe(k) for keys in READS.values() for k in keys}
    named |= {e.rstrip("*") for e in QUERY_WRITES if not e.startswith("re:")}
    wrong = [(k, got) for k in sorted(named | {k + "x" for k in named} | {k.rstrip("/") + "x" for k in named})
             if (got := matrix("query", k, write=True)) != any(_entry_matches(e, k) for e in QUERY_WRITES)]
    assert wrong == [], f"the matrix and QUERY_WRITES disagree on (key, matrix grants): {wrong}"


@pytest.mark.postgres
def test_query_can_write_the_chat_upload_marker_where_the_code_puts_it(matrix):
    """An upload whose marker is refused is refused itself, so the prefix in the code and the one in the matrix must stay the same."""
    source = (PYTHON / "app/services/chat_attachments/cancelled.py").read_text(encoding="utf-8")
    task = re.search(r'^TASK_NAME = "(\w+)"', source, re.M).group(1)
    prefix = re.search(r'^MARKER_PREFIX = f"([^"]+)"', source, re.M).group(1).replace("{TASK_NAME}", task)
    for role in ("query", "connectors"):                                        # connectors' janitor task settles the marker
        assert matrix(role, prefix + "o1/m1") and matrix(role, prefix + "o1/m1", write=True), role
