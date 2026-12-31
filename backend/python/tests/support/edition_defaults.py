"""Values the shared tests read here instead of hard-coding, where a build of the
product may differ. A build that differs replaces this one file."""

import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

# The keys fetch_full_record gives a SQL table's foreign-key neighbours under.
FK_PARENT_FIELD = "fk_parent_record_ids"
FK_CHILD_FIELD = "fk_child_record_ids"

# The field a JSON log line names its level in, and how it writes a warning.
JSON_LOG_LEVEL = ("level", "warning")

# Where usage data is pushed when the stored settings name no other place.
DEFAULT_METRICS_PUSH_URL = "https://metrics-collector.intellysense.com/collect-metrics"


def postgres_sync_state() -> dict[str, object]:
    """What PostgreSQLConnector keeps for the sync in progress, which its __init__ sets."""
    from app.connectors.sources.postgres.connector import SyncOutcome

    return {"sync_stats": SimpleNamespace(errors=0), "sync_outcome": SyncOutcome()}


def unit_test_fixtures() -> dict[str, object]:
    """Pytest fixtures, by name, that every unit test gets on top of ``tests/unit/conftest.py``.

    The unit conftest binds each one into its own namespace, so pytest finds them as if
    they were defined there; an autouse fixture applies to every unit test. A build that
    needs extra per-test setup or clean-up returns its fixtures here. Here there are none.
    """
    return {}


def worker_stages_extra() -> dict[str, bool]:
    """Labs flags this build pins beside the shared worker stages (Node's ``EDITION_WORKER_STAGES``), at the value
    a rig runs with: a legacy turn's resolved header carries them, so the turn reads none of them from the settings.
    Here there are none."""
    return {}


def agent_turn_live_settings_reads_extra() -> int:
    """How many more times an agent turn without a resolved header reads the settings document live in this build
    (its own flags, read where the shared ones are). Here none."""
    return 0


# The share of the code sandbox slots one org may hold (app.edition.sandbox_org_share).
SANDBOX_ORG_SHARE: float | None = None


def parser_identity_writers_extra() -> dict[tuple[str, str], str]:
    """Writers of ``hasIndexedCopy`` this build adds, ``(file under app/, function) -> why it writes no parser
    identity``, for ``tests/unit/modules/indexing/test_parser_identity_writers.py``. Here there are none."""
    return {}


def shipped_compose_files_extra() -> tuple[str, ...]:
    """Compose files in ``deployment/docker-compose/`` this build ships besides the shared ones, held to the shipped
    baseline (``tests/unit/harness/security/test_container_baseline.py``). Here none."""
    return ()


def compose_overlays_extra() -> tuple[str, ...]:
    """Compose files, by path from the repository root, this build ships as overlays on
    ``deployment/docker-compose/docker-compose.yml``, read over it as Compose merges them
    (``tests/unit/harness/security/test_sec_d_component_keys.py``). Here none."""
    return ()


def skill_candidates_are_their_learners_alone() -> bool:
    """Whether a learning-loop skill candidate is reached only by the person whose run learned it: no one else, an
    org admin included, lists or decides it, and a candidate with no recorded learner is no one's to decide. Here an
    org admin may decide any candidate."""
    return False


async def create_skill_edges(
    agent_key: str, skill_names: list[str], user_key: str, graph_provider: object, logger: object,
) -> list[str]:
    """``app.api.routes.agent._create_skill_edges`` in the bound org, as an agent create or update calls it."""
    from app.api.routes.agent import _create_skill_edges

    return await _create_skill_edges(agent_key, skill_names, user_key, graph_provider, logger)  # type: ignore[arg-type]


def neo4j_audited_writers_extra() -> frozenset[str]:
    """Cypher writers this build's Neo4j provider adds, each read for what it writes and checked against the schemas
    (``_AUDITED_CYPHER_WRITERS`` in ``tests/unit/schema/test_writer_payload_audit.py``, whose checks still hold the set
    closed: a writer of the provider missing from it, or a listed one the provider lacks, fails). A writer
    :func:`neo4j_untouched_writers_extra` names is one of these. Here none."""
    return frozenset()


def neo4j_untouched_writers_extra() -> dict[str, str]:
    """Cypher writers of this build's Neo4j provider that cannot change a hierarchy edge's children order stamps, and
    why (``UNTOUCHED`` in ``tests/unit/services/graph_db/test_neo4j_children_order_writers.py``). Here none."""
    return {}


def builtin_pack_digests_extra() -> dict[str, dict[str, str]]:
    """Released versions of the built-in skill packs this build ships besides the shared record
    (``tests/unit/agents/agent_loop/skills/fixtures/builtin_pack_digests.json``), ``{pack: {version: digest}}``.
    Here none."""
    return {}


def optional_plugin_packages() -> tuple[str, ...]:
    """Every package a build may leave out, relative to ``backend/python``: each plug-in and whatever exists only
    for one. The plug-in tests delete them all for the build with no plug-in, and let only them hold a client library."""
    return ("app/plugins/telemetry", "app/plugins/telemetry_push")


def default_plugins() -> list[str]:
    """What the checked-in ``app/plugins_manifest.py`` lists."""
    return ["app.plugins.telemetry", "app.plugins.telemetry_push"]


def extra_platform_events() -> dict[str, object]:
    """Platform events this build's own modules announce besides ``app.platform_events.catalog``: name -> ``Event``.
    ``tests/unit/platform_events/test_catalog.py`` checks every emit against both."""
    return {}


def extra_platform_event_fields() -> dict[str, str]:
    """What the fields of those events mean, where ``catalog.FIELDS`` does not already say: field -> description."""
    return {}


# Catalogued events that no code in this tree announces.
PLATFORM_EVENTS_NOT_EMITTED_HERE: frozenset[str] = frozenset()


def allowed_usage_collection_mentions() -> dict[tuple[str, str], str]:
    """Lines that still say "telemetry" in a tree built with no plug-in, besides the shared ones in
    ``tests/unit/plugins/test_stripped_build.py``: (file, text on the line) -> why it stays."""
    return {}


def extension_routers() -> bool:
    """Whether the build mounts routes of its own beside the shared query and entity routers
    (``query_extension_router``, ``entity_extension_router`` in ``app.edition_config``). Here it does not."""
    return False


def graph_provider_dirs_extra() -> tuple[str, ...]:
    """Directories under ``app/`` (with a trailing slash) holding this build's graph providers, which
    ``tests/unit/services/permissions/test_permission_writers_bump.py`` leaves out as it does the shared ones. Here
    there are none."""
    return ()


def permission_edge_delete_exemptions_extra() -> dict[str, str]:
    """Functions only this build has that ``tests/unit/services/permissions/test_permission_writers_bump.py`` adds to
    ``NO_BUMP`` (``path::function`` under ``app/`` -> why it may delete edges there without bumping). Here there are
    none."""
    return {}


def http_session_exemptions_extra() -> frozenset[str]:
    """Modules (paths under ``app/``) that open an aiohttp session without ``aiohttp_tracing``, beside the shared ones
    ``tests/unit/utils/test_http_client_events.py`` lists: a usage sender's own requests are not usage."""
    return frozenset()


def chat_loop_dirs_extra() -> tuple[str, ...]:
    """Directories under ``app/`` holding this build's own agent modules and routes, where a chat run's tools also
    come from: ``tests/unit/modules/agents/privacy/test_every_tool_has_a_class.py`` checks that none of them imports
    a module whose tools no chat offers. Here there are none."""
    return ()


def model_call_dirs_extra() -> tuple[str, ...]:
    """Directories under ``app/`` (with a trailing slash) holding this build's own model calls, which
    ``tests/unit/modules/agents/privacy/test_model_call_inventory.py`` leaves out: the build classifies them in an
    inventory of its own, with a test of its own. Here there are none."""
    return ()


def query_instruction_users_extra() -> tuple[str, ...]:
    """Files under ``app/`` that this build adds to the query-side users of ``app.utils.query_instruction`` that
    ``tests/unit/utils/test_query_instruction.py`` allows. Each embeds a search query, never a document. Here there
    are none."""
    return ()


def agents_run_as_the_caller() -> bool:
    """Whether every agent, a service-account agent included, works with the identified person asking's own
    access: its tools list and run with that person's own credentials and its knowledge is searched as them. The
    run itself is that person's in every build (no service token starts one), so this asks only about access.
    Here not: a service-account agent keeps its own access, the connections stored on the agent and its bound
    service account, else its creator, for knowledge."""
    return False


async def verify_loop_caller(user: dict[str, object]) -> None:
    """What an agent-loop route verifies of the person asking before the loop runs, for a driver that calls the
    route handler or the loop below the route (``tests/harness_replay/legacy_driver.py``,
    ``tests/contracts/golden_support.py``). Here nothing."""


def hand_kept_file_type_lists_extra() -> dict[str, tuple[int, str]]:
    """Entries this build adds to ``ALLOWED`` in ``tests/unit/config/file_types/test_single_source.py``
    (path under ``app/`` -> (count, reason)). Here none."""
    return {}


def record_diagnostic_exemptions_extra() -> frozenset[str]:
    """Node source files (paths under ``backend/nodejs/apps/src``) that may name a record processing diagnostic
    field for an unrelated purpose, which ``test_no_node_code_names_the_fields_yet`` then skips. Here none."""
    return frozenset()


def connector_service_keeps_an_entity_store() -> bool:
    """Whether the connector service's container defines ``entity_vector_store``. Here it does not."""
    return False


def golden_contract_patches() -> tuple[tuple[str, object], ...]:
    """``(target, value)`` patches the contract recordings (``tests/contracts``) apply while they run a golden
    scenario, for a rule this build adds that the shared goldens do not record. Here none."""
    return ()


def agent_context_extras(*, owner_key: str) -> dict[str, object]:
    """Fields this build's ``AgentContext`` takes beside the shared ones, for a test that builds one for an agent
    whose owner is ``owner_key``: the owner, whose live membership in the org gates the skills assigned to the agent."""
    return {"agent_owner_key": owner_key}


# Whether the parsing and extraction services read each requesting org's own settings. Here not: settings belong to the
# whole install.
WORKER_SETTINGS_PER_ORG = False


def waiting_status_writers_extra() -> tuple[dict[tuple[str, str], str], frozenset[tuple[str, str]]]:
    """Writers of QUEUED/NOT_STARTED this build adds to ``tests/unit/test_waiting_status_writers_stamp_the_clock.py``: those
    that set no ``queuedAtTimestamp`` ((path under ``app/``, function) -> why), and those that set it. Here none."""
    return {}, frozenset()


def path_value_error_baseline_extra() -> dict[str, int]:
    """Counts this build sets in ``BASELINE`` of ``tests/unit/utils/test_no_path_values_in_api_errors.py`` (path under ``app/``
    -> count), each replacing the shared count of a file this build changes. Here none."""
    return {}


def extra_edge_collections() -> frozenset[str]:
    """The edge collections this build adds through ``app.edition.extra_edge_schemas`` (``tests/unit/services/graph_db/
    test_extra_edge_schemas.py``). Here none."""
    return frozenset()


def connectors_exact_open_path() -> str:
    """An exact open path of the connectors service other than ``/health`` (``tests/unit/api/middlewares/test_websocket_auth.py``)."""
    return "/health/graph-db"


def refused_record_group_reindex_code() -> int:
    """What ``reindex_record_group_records`` answers a caller who may not reach the record group."""
    return 404


def golden_snapshot(path: Path) -> Path:
    """The snapshot a golden test compares with: ``path``, or this build's own copy of it where its output differs. Here
    ``path``."""
    return path


@pytest.fixture
def edition_chat_driver() -> None:
    """What a test that drives a chat route below its route guard (``tests/integration/test_chat_turn_*``,
    ``test_private_chat_turn_e2e.py``) needs from this build beyond ``loop_caller_verified``. Here nothing."""


def golden_records_of_this_build(path: Path) -> Path | None:
    """The file with the records of the golden file ``path`` that this build answers otherwise. Here none."""
    return None


def route_config_updates_to_set_config(config_service: object) -> None:
    """For a test that reads a connector's configuration writes off a mocked ``config_service.set_config``: the writes this
    build makes with ``update_config`` land there too. Here ``update_config`` reads and writes through the mock's
    ``get_config`` and ``set_config``."""
    from tests.support.config_double import bridge_cas

    bridge_cas(config_service)


def rig_config_nodes_extra() -> dict[str, object]:
    """Configuration nodes this build's reads need in the rigs' fake configuration service (``tests/support/config_service.py``),
    as they stand on a fresh install. Here none."""
    return {}


async def rig_update_config(config: object, key: str, value: object, *, default: object = None, **_kwargs: object) -> bool:
    """``update_config`` of the rigs' fake configuration service, as this build's ``ConfigurationService.update_config``
    takes it: here a mutator of the stored value, which may answer ``NO_CHANGE``."""
    from app.config.configuration_service import NO_CHANGE

    changed = value(await config.get_config(key, default))  # type: ignore[attr-defined, operator]
    if inspect.isawaitable(changed):
        changed = await changed
    return True if changed is NO_CHANGE else await config.set_config(key, changed)  # type: ignore[attr-defined]


def rig_unscoped_key(key: str) -> str | None:
    """The install-wide key the rigs' fake configuration service answers an org's read of ``key`` with, or ``None`` when
    ``key`` is not an org's key. Here every read is install-wide."""
    return None


async def compare_and_set_value(store: object, key: str, expected: object, new: object) -> bool:
    """``new`` under ``key`` only if the stored value still equals ``expected`` (``None``: only if nothing is stored). A
    compare on the decoded value, as ConfigurationService.compare_and_set_config makes it: read the value with the exact
    bytes it came from, then swap only those bytes (the store's compare-and-set takes the bytes)."""
    value, raw = await store.get_for_update(key)  # type: ignore[attr-defined]
    if value != expected:
        return False
    return await store.compare_and_set(key, raw, new)  # type: ignore[attr-defined]


def raw_llm_readers_extra() -> frozenset[str]:
    """Modules this build adds to ``RAW_LLM_READERS`` in ``tests/unit/harness/test_wp49_meter_all.py`` (paths under
    ``backend/python``): each reads the provider's model without handing it on. Here none."""
    return frozenset()


# The fields that make a service agent, on create or on an agent that becomes one.
NEW_SERVICE_AGENT: dict[str, object] = {"isServiceAccount": True}

# Whether a service agent has an account from the start and keeps one. If not, an administrator may take it away.
SERVICE_AGENTS_ARE_BOUND = False

# What a save that takes a service agent's account away is told when the agent has a source its editor cannot open.
REMOVED_SERVICE_ACCOUNT_ANSWER = "what it searches as can't be changed"


@pytest.fixture
def service_agent_caller() -> None:
    """Who makes and changes service agents in the shared route tests: here any editor."""


def add_service_agent_accounts(graph: object) -> None:
    """The service accounts ``NEW_SERVICE_AGENT`` names, in the in-memory graph of the agent route tests. Here it names none."""


def unauthenticated_routes_of_this_build() -> dict[str, frozenset[str]]:
    """Routes, by service module, that this build answers without a sign-in besides ``PUBLIC`` in
    ``tests/unit/api/test_ingest_scope.py``. Each is listed by method and exact path."""
    return {}
